import asyncio
import json
from typing import Any

from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from .config import settings
from .schemas import SummaryOutput
from .transcripts import verify_page_evidence

CHUNK_CHARS = 22_000
OVERLAP_CHARS = 1_000


class SummarizationError(RuntimeError):
    pass


def chunk_pages(pages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_size = 0
    for page in pages:
        text = str(page["text"])
        if current and current_size + len(text) > CHUNK_CHARS:
            chunks.append(current)
            overlap: list[dict[str, Any]] = []
            overlap_size = 0
            for previous in reversed(current):
                if overlap_size + len(str(previous["text"])) > OVERLAP_CHARS and overlap:
                    break
                overlap.insert(0, previous)
                overlap_size += len(str(previous["text"]))
            current = overlap
            current_size = overlap_size
        if len(text) > CHUNK_CHARS:
            if current:
                chunks.append(current)
                current = []
                current_size = 0
            for offset in range(0, len(text), CHUNK_CHARS - OVERLAP_CHARS):
                chunks.append(
                    [{"page": page["page"], "text": text[offset : offset + CHUNK_CHARS]}]
                )
            continue
        current.append(page)
        current_size += len(text)
    if current:
        chunks.append(current)
    return chunks


def _call_gemini(client: genai.Client, prompt: str) -> SummaryOutput:
    try:
        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=SummaryOutput,
                temperature=0,
            ),
        )
    except (errors.APIError, OSError, TimeoutError) as exc:
        raise SummarizationError(f"Gemini request failed: {exc}") from exc
    if not response.text:
        raise SummarizationError("Gemini returned an empty response")
    try:
        return SummaryOutput.model_validate_json(response.text)
    except (ValidationError, ValueError) as exc:
        raise SummarizationError(f"Gemini response failed the required JSON schema: {exc}") from exc


def summarize_pages(pages: list[dict[str, Any]]) -> SummaryOutput:
    if not settings.gemini_api_key:
        raise SummarizationError("GEMINI_API_KEY is not configured; transcript extraction can still complete")
    if not pages or not any(str(page.get("text", "")).strip() for page in pages):
        raise SummarizationError("No transcript text is available to summarize")
    client = genai.Client(api_key=settings.gemini_api_key)
    per_chunk: list[SummaryOutput] = []
    try:
        for chunk in chunk_pages(pages):
            page_source = "\n\n".join(f"[PAGE {p['page']}]\n{p['text']}" for p in chunk)
            prompt = (
                "Summarize only the supplied earnings-call transcript. Never infer or fill missing "
                "financial values. If a value or answer is absent, omit it. Every executive-summary "
                "claim, key point, risk, financial metric, and analyst Q&A must include a verbatim "
                "evidence quote and the page number shown in the source. Never create a quote. "
                "Use an empty list for absent sections.\n"
                "Return exactly the requested JSON schema.\n\nTRANSCRIPT PAGES:\n"
                f"{page_source}"
            )
            per_chunk.append(_call_gemini(client, prompt))
        merged_prompt = (
            "Consolidate these source-grounded partial summaries without introducing facts or "
            "changing values. Preserve the evidence and original page numbers for every claim. "
            "Remove duplicate metrics and Q&A. Return exactly the requested JSON schema.\n\n"
            + json.dumps([part.model_dump() for part in per_chunk], ensure_ascii=False)
        )
        summary = _call_gemini(client, merged_prompt) if len(per_chunk) > 1 else per_chunk[0]
    finally:
        client.close()
    evidence_items = [
        *(claim.evidence for claim in summary.executive_summary),
        *(claim.evidence for claim in summary.key_points),
        *(claim.evidence for claim in summary.risks_and_caveats),
        *(metric.evidence for metric in summary.financial_metrics),
        *(qa.evidence for qa in summary.analyst_qa),
    ]
    for evidence in evidence_items:
        if not verify_page_evidence(pages, evidence.page, evidence.quote):
            raise SummarizationError(
                f"Evidence is not an exact source quote on page {evidence.page}"
            )
    return summary


async def summarize_pages_async(pages: list[dict[str, Any]]) -> SummaryOutput:
    return await asyncio.to_thread(summarize_pages, pages)
