"""Pydantic request models for the Patent Workbench API."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class TabCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class TabPatch(BaseModel):
    name: str | None = Field(default=None, max_length=120)


class DocumentsAdd(BaseModel):
    text: str | None = None            # free text / pasted numbers / URLs
    numbers: list[str] | None = None   # pre-confirmed canonical numbers (upload flow)
    source: str = "manual"
    reading_model: str | None = None   # model for the full-text digest; None = cheapest
    read_figures: bool | None = None   # caption drawing sheets at intake; None = deploy default
    digest: bool | None = None         # digest at intake (1 call/doc); None = deploy default (off)


class DocumentNumberEdit(BaseModel):
    number: str = Field(min_length=4, max_length=40)


class BenchmarkSet(BaseModel):
    text: str = Field(min_length=1, max_length=2000)   # a number or a link containing one


class BenchmarkTranscribe(BaseModel):
    # Decline the cross-tab reuse offer and OCR the uploaded benchmark pages anew.
    reading_model: str | None = None


class FeatureItem(BaseModel):
    # One target feature added "one by one" with its own importance weight (1–5,
    # default 1). The weight feeds the candidate ranking: the primary rank key is
    # the sum of the weights a candidate discloses, broken by how many it matches.
    name: str = Field(min_length=1, max_length=4000)
    weight: int = Field(default=1, ge=1, le=5)
    # kind: "M" = mandatory/fundamental (drives the base score); "A" = additional (presence
    # raises the score, absence never lowers it). sl = stretch level 1-10 for A features:
    # how far the argument may be stretched (only meaningful when kind == "A").
    kind: str = Field(default="M")
    sl: int = Field(default=5, ge=1, le=10)


class BenchmarkFeatures(BaseModel):
    # The benchmark defined as a TARGET FEATURE COMBINATION. Two equivalent inputs:
    #   • spec     — one free-form window (everything together), no per-feature weights
    #   • features — a list of individually weighted features (added one by one)
    # When `features` is given it wins: the benchmark text is composed from the
    # weighted list and the weights drive scoring. Stored as the benchmark text and
    # read as-is by the matching/chat models; weights are kept separately.
    spec: str | None = Field(default=None, min_length=10, max_length=40000)
    features: list[FeatureItem] = []
    title: str | None = Field(default=None, max_length=200)


class NotebookConfig(BaseModel):
    notebook_id: str | None = None     # None/empty disconnects
    notebook_title: str | None = None
    source_ids: list[str] = []
    auto_add: bool = False             # mirror new candidates into the notebook


class NotebookCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class TabNlmProfile(BaseModel):
    """Pin a tab to an NLM auth profile (Google account). None/empty/'default' = default."""
    profile: str | None = Field(default=None, max_length=64)


class NotebookAddSelected(BaseModel):
    """Push a CHOSEN subset of the tab's documents into a CHOSEN notebook (vs
    /notebook/sync which mirrors everything fetched into the connected one).
    notebook_id picks the destination explicitly; None falls back to the tab's
    connected notebook (auto-creating one if needed)."""
    doc_ids: list[int] = []
    include_benchmark: bool = True
    notebook_id: str | None = None


class NotebookResync(BaseModel):
    """Reconcile app↔NLM source membership. By default scans the tab's own notebooks
    (connected + rollover siblings); notebook_ids overrides with an explicit set, and
    scan_all scans EVERY notebook in the account (slower, finds stray placements)."""
    notebook_ids: list[str] | None = None
    scan_all: bool = False


class NotebookSourceDelete(BaseModel):
    """Permanently delete sources from a notebook (dedup / free the 50-source cap)."""
    notebook_id: str = Field(min_length=1)
    source_ids: list[str] = Field(min_length=1)


class NotebookDistribute(BaseModel):
    """Fill candidates ACROSS several notebooks' free space (auto-split). doc_ids empty
    = every fetched candidate not yet in NLM. notebook_ids None = the tab's own
    notebooks that have room (most-free first); pass an explicit ordered list to control
    which notebooks receive them and in what order (manual 40+37-style splits)."""
    doc_ids: list[int] = []
    notebook_ids: list[str] | None = None
    include_benchmark: bool = False


# A pasted patent excerpt / long instruction is a legitimate question — cap it
# generously (the prompt builder clips per-turn history downstream) rather than
# rejecting a long message with an opaque 422.
MAX_QUESTION = 500_000


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION)
    model: str | None = None
    skills: list[str] = []
    use_documents: bool = True
    ask_notebook: bool = False
    full: bool = False                 # long-form answer; default = 1-2 sentence precise mode
    answer_format: str = ""            # ANSWER_FORMATS key; "" = default style
    focus_ids: list[int] = []          # selected candidates loaded with FULL primary text
    all_tabs: bool = False             # also give the model every OTHER tab's fetched docs


class AskNotebookRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION)


class PsaRequest(BaseModel):
    doc_ids: list[int] = Field(min_length=2, max_length=2)   # exactly D1 and D2
    model: str | None = None           # answer model; None = chat default
    use_discussions: bool = True       # 💬 feed ALL chats' exchanges about D1/D2 into the run
    stretch: bool = False              # 🪄 advocacy mode: argue disclosed, silent on gaps
    # What the run assesses as the CLAIMED INVENTION. Explicit, never inferred — the
    # basis used is recorded on the run message so a past run can always be read back.
    #   'benchmark' (default, unchanged) — the benchmark document
    #   'features'  — the benchmark's weighted target features
    #   'text'      — basis_text verbatim (e.g. a feature pasted in the chat box); it
    #                 REPLACES the benchmark, which is then not sent at all
    basis: Literal["benchmark", "features", "text"] = "benchmark"
    basis_text: str | None = Field(default=None, max_length=MAX_QUESTION)


class DeepCompareRequest(BaseModel):
    model: str | None = None           # answer/compile model (chat dropdown)
    skills: list[str] = []
    question: str | None = Field(default=None, max_length=MAX_QUESTION)
    doc_ids: list[int] | None = None   # subset to analyze; None/empty = all candidates
    reading_model: str | None = None   # model that reads full texts; None = cheapest
    skip_scored: bool = False          # CONTINUE mode: only read candidates not yet full-read
    # batch = cap this run to the top-N candidates that still need reading, most-promising
    # first (by prior score). Lets 'Best match' process 50 at a time — intermediate results,
    # re-launchable — instead of one long pass. 0/None = no cap (read the whole set).
    batch: int | None = Field(default=None, ge=1, le=500)


class NlmRateRequest(BaseModel):
    force: bool = False                 # re-rate candidates that already have an NLM score
    doc_ids: list[int] | None = None   # subset to rate; None/empty = every fetched candidate


class NlmShortlistRequest(BaseModel):
    # Free, broad pre-filter: ONE NotebookLM fan-out question (grounded on the
    # sources, no token cost to us) returns which documents disclose the benchmark's
    # feature combination → narrows 100s of candidates to a handful before the
    # expensive opus verification. None question = build it from the benchmark.
    question: str | None = Field(default=None, max_length=MAX_QUESTION)
    # restrict the query to ONE notebook (e.g. the just-consolidated one → a single
    # global best/second-best pick); None = fan across every notebook the candidates live in
    notebook_id: str | None = None


class PipelineRequest(BaseModel):
    """Run consolidate → shortlist → debate as ONE resumable background job. resume=True
    continues an interrupted job from its last completed step (reusing the notebook it
    already created); otherwise title + doc_ids start a fresh run."""
    title: str = Field(default="", max_length=200)
    doc_ids: list[int] | None = None       # explicit finalists; None → auto-pick Claude's top_n
    top_n: int = Field(default=49, ge=1, le=49)   # funnel size when doc_ids is None (49+benchmark=50-cap)
    include_benchmark: bool = True
    consolidate_only: bool = False         # stop after copying the 49 in — no shortlist, no NLM query
    resume: bool = False


class NlmScreenRequest(BaseModel):
    """🔬 NLM mega-screen: evaluate an arbitrarily large candidate pool for FREE by
    rotating batches through ONE dedicated screening notebook (free tier = 50 sources).
    Each round: benchmark + carry-forward survivors + a fresh batch → one holistic
    ranking question; survivors compete every round (cross-batch calibration), every
    doc ever named lands in a graduates ledger; finalize refills the notebook with the
    ledger's best and writes the global shortlist (shortlisted + nlm_rank). Resumable;
    quota exhaustion auto-pauses and auto-resumes. NLM = recall pre-filter — ranking
    authority stays with the 🏆 Claude verification of the finalists."""
    resume: bool = False
    doc_ids: list[int] | None = None       # None = every fetched candidate
    include_screened: bool = False         # False = skip docs already screened earlier
    batch_size: int = Field(default=39, ge=5, le=48)
    survivor_cap: int = Field(default=10, ge=1, le=20)
    # 49 = NLM's true max (benchmark takes the 50th source slot): a full final
    # notebook doubles as a durable "come back later" artifact (user 2026-08-06).
    target: int = Field(default=49, ge=5, le=49)   # finalize shortlist size

    @model_validator(mode="after")
    def _fits_notebook(self):
        # 1 benchmark + survivors + fresh batch must fit the 50-source notebook cap
        if 1 + self.survivor_cap + self.batch_size > 50:
            raise ValueError("1 benchmark + survivor_cap + batch_size must be ≤ 50 "
                             f"(got {1 + self.survivor_cap + self.batch_size})")
        return self


class ClaimsAuditRequest(BaseModel):
    """🧾 Claims audit (experiment stage, t11 lesson): re-screen the mega-screen's
    GRADUATES with a MUST-feature checklist question — every claim must carry an
    exact verbatim quotation, which is then verified in code against the stored
    document text (hallucinated quotes score 0). The shortlist cut becomes a
    weighted MUST-claim score: globally comparable across rounds, immune to the
    round bias that made the rank-cut miss 48 of 66 opus champions on t11.
    Dry-run by default — shortlisted/nlm_rank are only rewritten with apply=true."""
    resume: bool = False
    doc_ids: list[int] | None = None       # None = every 'graduate' of the mega-screen
    # scope='corpus' sweeps EVERY fetched doc instead of the graduate subset — the
    # primary-screen mode (t11/t14 reject sweeps proved survivor-mode rank-cuts
    # lose champions; a full-corpus MUST sweep is FN-proof and costs ~1 round/35 docs)
    scope: str | None = Field(default=None, pattern="^(graduates|corpus)$")
    # quoted answers are long: ~12 docs/round keeps the reply under NLM's cut-off;
    # quotes-free replies are numbers-only, so ~35 docs/round fit (stage-1/2a mode)
    batch_size: int | None = Field(default=None, ge=5, le=45)  # None = 12 quoted / 35 free
    target: int = Field(default=49, ge=5, le=49)   # shortlist size when applied
    apply: bool = False                    # True = write shortlisted + nlm_rank
    # target flow stages (2026-08-12): which benchmark feature kind to assess, and
    # whether every claim must carry a verbatim quotation (the code-verified trust
    # layer) or run in the cheap quotes-free recall mode.
    features: Literal["must", "additional"] = "must"
    quotes: bool = True
    # stage 2b (user's two-tier refinement 2026-08-12): quote-verify ONLY the
    # doc×feature pairs a finished quotes-free ADDITIONAL run (stage 2a) claimed.
    # Answers are bounded (~4 pairs/doc), so bigger quoted batches fit a round.
    pairs: bool = False

    @model_validator(mode="after")
    def _claims_defaults(self):
        if self.pairs and (self.features != "additional" or not self.quotes):
            raise ValueError("pairs mode is stage 2b: features='additional' with "
                             "quotes=true (it verifies a finished 2a run's claims)")
        if self.batch_size is None:
            self.batch_size = 20 if self.pairs else 12 if self.quotes else 35
        elif self.quotes and self.batch_size > 20:
            raise ValueError("quoted mode: batch_size must be ≤ 20 (answers truncate)")
        return self


class CrossTabScanRequest(BaseModel):
    """🏆 Best-match cross-tab scan: digest-check every OTHER tab's fetched document
    against THIS tab's benchmark and import any that covers ≥1 target feature as a
    first-class candidate here (with the covered features indicated)."""
    model: str | None = None


class DigestRescoreRequest(BaseModel):
    """♻️ Re-check: re-score candidates against the CURRENT benchmark from their stored digests
    — no full-text re-read. Scope, in priority order: all_docs → EVERY candidate with a digest
    (batched); doc_ids → the UI's ranked top-N; else top_n by current score."""
    doc_ids: list[int] | None = None
    top_n: int = Field(default=49, ge=1, le=50)
    # no count cap: the endpoint batches, so scope is bounded by how many candidates have a
    # digest, not by the prompt budget.
    all_docs: bool = False
    model: str | None = None


class CombiScreenRequest(BaseModel):
    """🩺 STAGE 0 — the fast, generous cut: rank every digested candidate by how many elements
    it could plausibly disclose and keep the top_n for the rigorous pass. Cheapest model,
    short digest extract, terse output. Recall over precision: what it drops is never seen
    again."""
    model: str | None = None
    top_n: int = Field(default=50, ge=2, le=284)


class CombiScanRequest(BaseModel):
    """🔎 STAGE 1: map element coverage rigorously, then derive the pairs that together cover
    everything. doc_ids = the 🩺 screen's shortlist (the usual path); omit to scan EVERY
    digested candidate — thorough but slow on a large corpus."""
    model: str | None = None
    doc_ids: list[int] | None = None
    top_pairs: int = Field(default=20, ge=1, le=100)   # how many pairs to return


class CombiVerifyRequest(BaseModel):
    """🔎 STAGE 2: re-read the shortlisted finalists' FULL primary text against the elements,
    replacing their summary-based stage-1 verdicts with citable ones."""
    doc_ids: list[int] = Field(min_length=1, max_length=24)
    model: str | None = None
    top_pairs: int = Field(default=20, ge=1, le=100)


class DecomposeRequest(BaseModel):
    """🔬 Propose a split of the claimed invention into separable elements. Proposes only —
    the result is reviewed and saved through the normal features path. Source, in order:
    'features' (the benchmark's mandatory features), 'benchmark' (its claims), 'text'."""
    # 'additional' splits ONLY the additional features and returns the mandatory ones
    # untouched — re-splitting elements that are already granular would re-cut the claim
    # and throw away wording the user has already reviewed.
    source: Literal["features", "additional", "benchmark", "text", "whole"] = "features"
    text: str | None = Field(default=None, max_length=MAX_QUESTION)
    model: str | None = None


class DigestBackfillRequest(BaseModel):
    """🔁 Generate the digests that are MISSING, putting those candidates back in scope for
    every digest-based tool. One call per missing document — always user-triggered."""
    model: str | None = None


class AdditionalReadRequest(BaseModel):
    """➕ Additional read: check the benchmark's ADDITIONAL (A) features against candidates'
    stored digests in bulk passes (no full-text re-read). Scope, in priority order:
    all_docs → EVERY candidate with a digest; doc_ids → that exact set (the UI sends its
    top-N in ranked order); else top_n by Claude score."""
    doc_ids: list[int] | None = None
    top_n: int = Field(default=10, ge=1, le=50)
    # all_docs has no count cap on purpose — the endpoint batches, so the scope is bounded
    # by how many candidates actually have a digest, not by the prompt budget.
    all_docs: bool = False
    model: str | None = None


class CombiIdealRequest(BaseModel):
    """🏆 Chat-grade ideal pair: answer the canonical 'ideal combination of two documents
    covering the whole benchmark (dependent claims included, stretch allowed)' question
    through the CHAT pipeline (same grounding, same model choice as the 💬 chat), then
    re-read the chosen pair's full texts so the coverage matrix reflects that answer.

    anchored=True pins document A to the tab's BEST reference (the shortlist's #1,
    else the matrix anchor) and asks only for the complement B that adds the most
    ADDITIONAL-feature coverage — the primary-reference logic (user, 2026-08-15):
    a globally-optimal pair of weaker documents is not the combination you argue
    when a stronger single reference exists. anchor_doc_id overrides the pin."""
    model: str | None = None
    anchored: bool = False
    anchor_doc_id: int | None = None


class CombiPair(BaseModel):
    """One candidate PAIR the UI asks to judge for combinability. a_features / b_features =
    the mandatory feature names each reference uniquely supplies (for the LLM's context)."""
    a_id: int
    b_id: int
    a_features: list[str] = Field(default_factory=list)
    b_features: list[str] = Field(default_factory=list)


class CombiMotivationRequest(BaseModel):
    """🧩 Combi: judge whether each given document PAIR is genuinely combinable (motivation to
    combine) to cover the benchmark. The UI sends its top complete pairs; one bulk LLM pass."""
    pairs: list[CombiPair] = Field(default_factory=list)
    model: str | None = None
    # 'must' = A+B both needed for the mandatory claim; 'additional' = A (anchor) already covers
    # the mandatory claim and B adds optional features (the matrix's additional-mode pairs).
    mode: str = "must"


class NotebookConsolidate(BaseModel):
    """Create ONE new notebook (user-named) and copy a chosen set of the tab's
    candidates (+ benchmark) into it, then connect the tab — so a single global
    🏆 best-match query can compare them all. doc_ids None = every fetched candidate."""
    title: str = Field(min_length=1, max_length=200)
    doc_ids: list[int] | None = None
    include_benchmark: bool = True


class NlmChallengeRequest(BaseModel):
    # Confront NotebookLM (grounded on the docs) with Claude's top picks in ONE query
    # and ask it to reconcile the divergence. doc_ids overrides "Claude's top picks".
    doc_ids: list[int] | None = None


class ReconcileRequest(BaseModel):
    model: str | None = None           # cheap model by default — this is one small call
    min_delta: float = 2.0             # only candidates whose two scores differ by >= this


class AnswerFormatEdit(BaseModel):
    """✎ Edit a 📐 answer-format preset's instruction text in place (no document
    upload). Empty/whitespace-only text = reset to the built-in default."""
    text: str = Field(default="", max_length=40000)


class TetDocText(BaseModel):
    """📄 Add a TET supporting document from PASTED text (amended set of claims,
    applicant arguments, new description …) to the active tab."""
    kind: str
    name: str | None = Field(default=None, max_length=200)
    text: str = Field(min_length=20, max_length=2_000_000)


class Tet123Request(BaseModel):
    """⚖ Run the Art. 123(2) check over the tab's TET documents."""
    model: str | None = None


class LessonCreate(BaseModel):
    skill: str
    lesson: str = Field(min_length=1, max_length=8000)


# ---------- knowledge graph ----------

class KgClassifyRequest(BaseModel):
    """Ask the LLM to place a feature in the cross-tab taxonomy and return an existing
    node to link to (if any) + a draft field›block›function›option path to confirm."""
    feature_name: str = Field(min_length=1, max_length=4000)
    tab_id: int | None = None
    doc_id: int | None = None
    model: str | None = None


class KgAttachRequest(BaseModel):
    """Confirm/persist a classification (the [Link]/[New] step). Either link to an
    existing node_id, or create the field›block›function›option chain from the draft."""
    feature_name: str = Field(min_length=1, max_length=4000)
    node_id: int | None = None                 # link to this existing node…
    field: str | None = Field(default=None, max_length=200)   # …or build this path
    block: str | None = Field(default=None, max_length=200)
    function: str | None = Field(default=None, max_length=200)
    option: str | None = Field(default=None, max_length=200)
    related_blocks: list[str] = []
    tab_id: int | None = None
    doc_id: int | None = None
    status: str | None = None
    note: str | None = Field(default=None, max_length=2000)


class KgNodePatch(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    parent_id: int | None = None               # reparent (may be null → root)
    reparent: bool = False                     # explicit: apply parent_id even if null


class KgEdgeRequest(BaseModel):
    src_id: int
    dst_id: int
    rel: str = "related"


class KgRebuildRequest(BaseModel):
    tab_id: int | None = None                  # None = every tab
    model: str | None = None
    clear: bool = False                        # wipe the graph first


class ClaudeSearchRequest(BaseModel):
    """🔎 Claude prior-art search: Claude finds candidates itself (no user proposal)."""
    model: str | None = None            # None → CHAT default
    max_add: int = 25                   # cap on candidates added per run
    min_relevance: float = 5            # triage floor (0-10) for a pick to be added
    before: str | None = None           # 'YYYY-MM-DD' priority cut-off; None → benchmark's
    n_queries: int = 8
    use_web: bool = True                # extra Claude WebSearch lane
    use_citations: bool = True          # seed with the benchmark's citations
    use_google: bool = False            # run queries on Google Patents from our IP (risks a block)
    dry_run: bool = False               # only list the picks, add nothing


class PasteImportRequest(BaseModel):
    """📋 Paste-in import: an answer copied from the Claude app. Without `numbers` the
    call only previews what was found; with `numbers` those (a subset of the preview)
    are added as source='claude-app' candidates."""
    text: str
    numbers: list[str] | None = None
