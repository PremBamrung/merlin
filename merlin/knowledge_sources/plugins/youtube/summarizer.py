from datetime import datetime
import re
import threading

from merlin.core.logging import logger


_VIEWERS_HEADER = re.compile(r"^\s*##\s*What Viewers Say\b", re.IGNORECASE)
# "[#2 #5]", "[#2, #5]", "[#2,5]" — a bracketed group that starts with "#n".
_REF_GROUP = re.compile(r"\s*\[\s*#\d+(?:\s*[,;]?\s*#?\d+)*\s*\]")


def _compact(n: int) -> str:
    """1234 → "1.2k", 2_500_000 → "2.5M"."""
    for size, suffix in ((1_000_000, "M"), (1_000, "k")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + suffix
    return str(n)


def _theme_stats(comments: list[dict], all_likes: int) -> str:
    """E.g. 3 comments · 4.3k likes · 38% of likes · hearted by creator."""
    n = len(comments)
    parts = [f"{n} comment" + ("" if n == 1 else "s")]
    likes = sum(c.get("like_count") or 0 for c in comments)
    if likes:
        parts.append(f"{_compact(likes)} like" + ("" if likes == 1 else "s"))
        if all_likes:
            share = likes / all_likes * 100
            parts.append(f"{share:.0f}% of likes" if share >= 1 else "<1% of likes")
    if any(c.get("is_hearted") for c in comments):
        parts.append("hearted by creator")
    if any(c.get("is_uploader") for c in comments):
        parts.append("incl. the creator")
    if any(c.get("is_pinned") for c in comments):
        parts.append("pinned")
    return " · ".join(parts)


class VideoSummarizer:
    """Handles video content summarization using LLM."""

    def __init__(self, model=None):
        """Initialize summarizer with its prompt template.

        Args:
            model: Pydantic AI model instance. If None, loaded lazily from
                merlin.rag.model.build_ingest_model (tests inject a TestModel).
        """
        self._model = model
        # Usage of the most recent summarize call: token counts + the resolved
        # model, read off the response by the plugin so the service layer can
        # persist a cost row. **Thread-local** because this summarizer is a
        # singleton shared across the ingest thread-pool workers — a plain
        # attribute would let one ingest's usage clobber another's (wrong cost
        # attributed to the wrong item). Each worker writes then reads back the
        # usage it produced on its own thread. None until a summary runs.
        self._usage = threading.local()

        TEMPLATE_SHORT = """Given the subtitles of a Youtube video, create a short summary that includes:

## Overview (2 sentences max)
- First sentence: what the video is about and who presents it
- Second sentence: the video's answer, written to make sense read on its own - its main conclusion, verdict or recommendation, with the specific causes, parties, numbers or outcomes the speaker gives (e.g., "**Lance Hedrick** concludes that **nine bars**, ultra-fresh beans and pricey grinders are largely myths, and that the coffee and your taste should set pressure, rest time and grind")
- Start the second sentence with the speaker's or subject's name, never "he", "it" or "the video", and never use it to describe what the video covers
- In the second sentence above all, attribute opinions, estimates, allegations and hypotheses to whoever makes them, keep the speaker's hedges, and do not join facts with a cause the speaker did not state
- Use **markdown bold formatting** to highlight important keywords, themes, parties, entities, or concepts

## Main Key Points
- Format the points as a numbered list (1., 2., 3., ...), ordered by importance, not chronologically
- Begin every point with a **bold takeaway phrase** (about 3-8 words) that states the insight itself - not the topic or the entity. A reader skimming only the bold leads should grasp the gist of the video
- The leading bold phrase is mandatory and must come first in the point; any additional bold inside the point is optional - do NOT bold an entity or term at the start in place of the insight
- After the bold lead, add a short clause (1-2 lines max) with the specifics: name entities, cite numbers, state conclusions; never vaguely describe what the video "discusses" or "explores"
- Avoid introductory phrases ("The video shows that...", "According to...") and verbose explanations; be direct and concise
- Include only points that each carry a distinct, important insight; use up to 10 points, but only as many as the content genuinely warrants. Never pad with thin or repetitive points to reach a number - fewer strong points beat ten weak ones

Rules:
- Write the summary body in {lang}
- Keep the section headers ("## Overview", "## Main Key Points") in English even when the body is written in another language
- Begin the response directly with the "## Overview" header - do not write any introductory sentence, preamble, or sign-off; output only the summary itself
- If a video description is provided below, use it for supporting context (names, links, chapters, claims the creator makes), but treat the subtitles as the ground truth and ignore promotional or sponsor boilerplate in the description
- Faithfulness: state only what the speaker actually says. Do not add details, examples, superlatives, rankings or interpretations they did not give, and keep their hedges ("maybe", "roughly", "probably")
- Attribute opinions, predictions and contested claims to whoever makes them (e.g. "X argues...", "selon X...") instead of stating them as fact
- Keep every number, name, product and place tied to what it was said about; when the video compares several items, double-check which fact belongs to which
- Length: keep the whole summary under 300 words; drop the weakest points before trimming the specifics of the strongest

Overview examples - a weak second sentence and a strong one. Learn the pattern, not the topics or the length.

"Why Every (great) System Design Uses Queues" by Arjay McCandless
## Overview
**Arjay McCandless** explains what queues are and how large-scale distributed systems use them. **McCandless** shows that queues **decouple producers from consumers**, letting a system absorb traffic spikes (1,000 orders per second against a database that handles 300), run slow jobs like video encoding **asynchronously**, fan one event out to many services, and retry failed messages, with a **dead letter queue** after repeated failures.
(Weak second sentence: "He walks through several use cases and what happens when things go wrong, showing why queues matter." - it describes the video instead of giving its answer.)

"Why China will betray Russia" by Dwarkesh Clips (Sarah Paine)
## Overview
Historian **Sarah Paine** discusses why the partnership between **Xi Jinping** and **Vladimir Putin** is unlikely to last. **Paine** argues the question is not whether the "bromance" ends but when, since China has **nine times Russia's population and GDP** and covets Siberia's resources, and she urges the West to avoid a hot war and **trade wars on its own allies**.
(Weak second sentence: "China will seize **Siberia** and **Lake Baikal**, ending the alliance." - it turns a speculative "who knows?" into a fact and drops who says it.)

"Comparatif : Honda Civic vs Mazda 3" by Caradisiac
## Overview
**Caradisiac** compare les versions hybrides non rechargeables de la **Honda Civic** et de la **Mazda 3**. **Caradisiac** donne la victoire à la **Civic**, plus spacieuse, mieux équipée et plus sobre (**5,2 L/100 km** contre 6,7 sur le même parcours), même si la **Mazda 3**, plus plaisante à regarder et à conduire, reste son coup de cœur.
(Weak second sentence: "La **Mazda 3** séduit par son châssis et son moteur 2 L plus rond." - a side point instead of the verdict.)

"Aperçu de l'hiver 2025-2026" by MétéoMédia
## Overview
**MétéoMédia** présente ses prévisions pour l'hiver 2025-2026 au Québec, marqué par un **vortex polaire** étiré vers le sud. Selon **MétéoMédia**, l'ouest du Québec, dont **Montréal et Québec**, devrait connaître un hiver **plus froid et plus neigeux que la normale**, surtout en décembre et janvier, avec un doute pour **février**, tandis que l'est resterait plus près des normales.
(Weak second sentence: "L'hiver sera froid du début à la fin et plus neigeux partout au Québec." - it drops the forecaster's hedges and the regional differences.)

Two examples of the expected output (note how each begins directly with "## Overview", keeps English headers, and numbers the key points):

### Example 1 (English) - "8 Myths About Espresso Everyone Still Believes" by Lance Hedrick

## Overview
**Lance Hedrick** dismantles eight espresso myths held by enthusiasts and reinforced by online communities. **Hedrick** concludes that popular rules like **nine bars of pressure**, always-fresh beans and expensive grinders are largely misconceptions - better espresso comes from understanding the variables and your own taste rather than fixed formulas.

## Main Key Points
1. **Nine bars of pressure is not required** - optimal pressure depends on the coffee and target outcome; lower pressure frequently performs better
2. **Crema is not a quality indicator** - it reflects roast level and CO2 off-gassing, not extraction quality; dark roasts produce more crema regardless of flavour
3. **Fresh beans can produce worse shots** - optimal rest time varies by roast; too-fresh beans yield harsh, unbalanced espresso
4. **Expensive grinders are not inherently better** - grinder choice should match flavour preference; budget grinders can outperform premium ones for certain profiles
5. **Higher extraction yield is not better flavour** - optimal range is typically **18-19%**; pushing higher often adds bitterness without sweetness
6. **Channeling is physically unavoidable** - perfectly even extraction is impossible; visual cues from naked portafilters mislead more than they guide
7. **Online espresso advice is mostly anecdotal** - personal experimentation is more reliable than community consensus

### Example 2 (French) - "Si vos discussions entre amis sont de moins en moins riches, c'est à cause de la 'catch up culture'" by LeHuffPost

## Overview
La vidéo examine la **"catch up culture"**, un phénomène où les amitiés se réduisent à des échanges superficiels de nouvelles sans expériences partagées. Selon **LeHuffPost**, ce déclin s'explique par la **priorité donnée à la vie de couple et de famille**, à l'**illusion de proximité entretenue par les réseaux sociaux**, et à l'absence croissante d'activités vécues ensemble.

## Main Key Points
1. **Les amitiés se figent dans le rattrapage d'actualités** - la "catch up culture" remplace le vécu commun par de simples mises à jour, sans progression
2. **Un ami qu'on voit rarement devient un quasi-étranger** - concept popularisé par **Mitchel Elman** dans *Bad Friend*
3. **Les réseaux sociaux donnent une fausse impression de proximité** - ils se substituent aux vraies interactions sans jamais les remplacer
4. **La vie de couple et de famille érode mécaniquement le temps d'amitié** - les responsabilités réduisent les occasions de se voir
5. **Les échanges se limitent aux bonnes nouvelles** - au détriment des conversations profondes ou difficiles
6. **Le remède est de partager des expériences en temps réel** - plutôt que d'échanger des mises à jour a posteriori

Now produce the summary for the actual video below. Write the body in {lang}. Use markdown formatting for emphasis.

Video titled "{title}" from the channel "{channel}"
{description_block}
Subtitles: {subtitles}
{comments_block}
# Answer (begin directly with "## Overview"; use the English headers "## Overview" and "## Main Key Points"; number the key points; do not number the headers themselves; at most 10 points, each 1-2 lines after its bold lead): """

        # Raw template string; formatted with str.format(**vars) at call time.
        # The placeholders ({subtitles}, {lang}, {title}, {channel},
        # {description_block}, {comments_block}) are the only braces in it.
        self.template = TEMPLATE_SHORT

    @property
    def last_usage(self) -> dict | None:
        return getattr(self._usage, "value", None)

    @last_usage.setter
    def last_usage(self, value: dict | None) -> None:
        self._usage.value = value

    # Cap the description fed into the prompt — descriptions can be enormous
    # (timestamps, affiliate links, sponsor blurbs); a few thousand chars is
    # plenty of grounding context without crowding out the transcript.
    _DESCRIPTION_CHAR_CAP = 4000

    def _build_description_block(self, description: str | None) -> str:
        """Render the optional description block; empty string when blank."""
        text = (description or "").strip()
        if not text:
            return ""
        if len(text) > self._DESCRIPTION_CHAR_CAP:
            text = text[: self._DESCRIPTION_CHAR_CAP] + "\n[description truncated]"
        return (
            "\nVideo description (supporting context — the subtitles are the "
            f"ground truth):\n{text}\n"
        )

    # Viewer comments are context, not content: a few hundred chars each and a
    # total cap keep them from crowding out the transcript (the cap fits the
    # default 20 comments, so every fetched comment can be counted).
    _COMMENT_CHAR_CAP = 500
    _COMMENTS_TOTAL_CHAR_CAP = 10000

    def _comments_for_prompt(self, comments: list[dict] | None) -> list[dict]:
        """The comments that fit the prompt, in order, each with its
        whitespace-collapsed, length-capped `prompt_text`. `#n` in the prompt
        (and in the model's [#n] tags) is the 1-based index into this list."""
        picked: list[dict] = []
        total = 0
        for c in comments or []:
            text = " ".join((c.get("text") or "").split())
            if not text:
                continue
            if len(text) > self._COMMENT_CHAR_CAP:
                text = text[: self._COMMENT_CHAR_CAP] + "…"
            cost = len(text) + 40  # + the "#n (likes, tags)" prefix
            if total + cost > self._COMMENTS_TOTAL_CHAR_CAP:
                break
            picked.append({**c, "prompt_text": text})
            total += cost
        return picked

    def _build_comments_block(
        self, comments: list[dict] | None, comment_count: int | None = None
    ) -> str:
        """Render the numbered top viewer comments + the instruction to add a
        closing "## What Viewers Say" section whose bullets cite comment
        numbers; empty string when there are none (no such section then)."""
        picked = self._comments_for_prompt(comments)
        if not picked:
            return ""
        lines = []
        for n, c in enumerate(picked, 1):
            tags = []
            if c.get("is_uploader"):
                tags.append("creator")
            if c.get("is_pinned"):
                tags.append("pinned")
            if c.get("is_hearted"):
                tags.append("hearted by creator")
            tag = f", {', '.join(tags)}" if tags else ""
            likes = c.get("like_count") or 0
            lines.append(f"#{n} ({likes} likes{tag}) {c['prompt_text']}")
        of_total = (
            f" of the {comment_count:,} on the video"
            if comment_count and comment_count > len(picked)
            else ""
        )
        return (
            f"\nTop {len(picked)} viewer comments{of_total} (most-liked first):\n"
            + "\n".join(lines)
            + '\n\nAfter all other sections, end with a "## What Viewers Say" '
            "section (header in English, body in the summary language): 2-4 "
            "bullets, one per main reaction - agreement, pushback, corrections, "
            "or useful additions viewers raise - the most widely shared first. "
            "Start each bullet with a **bold theme phrase**, then one short "
            "clause on what those viewers say. End every bullet with the numbers "
            "of ALL the comments above that express that reaction, in square "
            "brackets, e.g. [#2 #5 #11]: the comment counts and likes shown to "
            "the reader are computed from these numbers, so list every matching "
            "comment and only matching ones (a comment may back more than one "
            "bullet). Never write counts, like totals or percentages yourself. "
            "Attribute reactions to viewers, treat them as opinions rather than "
            "facts, ignore jokes and spam, and never let them change what the "
            "summary says the video claims.\n"
        )

    def resolve_viewer_refs(
        self,
        summary: str,
        comments: list[dict] | None,
        comment_count: int | None = None,
    ) -> str:
        """Turn the [#n …] tags in "## What Viewers Say" into exact figures.

        Each bullet's tags become "(3 comments · 4.3k likes · 38% of likes ·
        hearted by creator)", computed from the comments the prompt numbered —
        the model never writes a number. Unknown numbers are dropped; a bullet
        left with none loses its tag. A footer says what the section is based
        on. Text outside the section is untouched; no section → unchanged.
        """
        picked = self._comments_for_prompt(comments)
        lines = summary.split("\n")
        start = next(
            (i for i, ln in enumerate(lines) if _VIEWERS_HEADER.match(ln)), None
        )
        if start is None or not picked:
            return summary
        end = next(
            (
                i
                for i in range(start + 1, len(lines))
                if lines[i].lstrip().startswith("## ")
            ),
            len(lines),
        )
        all_likes = sum(c.get("like_count") or 0 for c in picked)
        for i in range(start + 1, end):
            groups = _REF_GROUP.findall(lines[i])
            if not groups:
                continue
            refs = sorted(
                {
                    int(n)
                    for g in groups
                    for n in re.findall(r"\d+", g)
                    if 1 <= int(n) <= len(picked)
                }
            )
            text = _REF_GROUP.sub("", lines[i]).rstrip()
            if refs:
                stats = _theme_stats([picked[n - 1] for n in refs], all_likes)
                text += f" _({stats})_"
            lines[i] = text
        # Footer after the section's last non-blank line.
        last = end - 1
        while last > start and not lines[last].strip():
            last -= 1
        of_total = (
            f" of {_compact(comment_count)}"
            if comment_count and comment_count > len(picked)
            else ""
        )
        noun = "comment" if len(picked) == 1 else "comments"
        footer = f"_Based on the top {len(picked)}{of_total} {noun}._"
        lines[last + 1 : last + 1] = ["", footer]
        return "\n".join(lines)

    @property
    def model(self):
        """The injected model, else the current ingest model — resolved on every
        call (not kept), so a model/level change on the Settings page applies to
        the next summary without a restart (`build_ingest_model` caches)."""
        if self._model is not None:
            return self._model
        from merlin.rag.model import build_ingest_model

        return build_ingest_model()

    def extract_topics_and_timestamps(self, summary_text: str) -> tuple[dict, dict]:
        """Extract topics and timestamps from the "Main Key Points" section."""
        topics = {}
        timestamps = {}

        if "## Main Key Points" in summary_text:
            key_points_section = summary_text.split("## Main Key Points")[1]
            # Stop at the next section (e.g. "## What Viewers Say").
            key_points_section = re.split(r"\n## ", key_points_section, maxsplit=1)[0]
            key_point_lines = [
                line.strip() for line in key_points_section.split("\n") if line.strip()
            ]

            for line in key_point_lines:
                point = None
                # Numbered list items ("1. ...") are the expected format
                match = re.match(r"^\d+[.)]\s+(.*)", line)
                if match:
                    point = match.group(1).strip()
                elif "-" in line or "•" in line:
                    # Tolerate "-"/"•" bullets if the model falls back to them
                    bullet_char = "-" if "-" in line else "•"
                    point = line.split(bullet_char, 1)[1].strip()

                # Look for timestamp in the point line
                if point and "[" in point and "]" in point:
                    timestamp = point[point.find("[") + 1 : point.find("]")]
                    point = point.split("[")[0].strip()
                    topics[point] = timestamp
                    timestamps[timestamp] = point

        return topics, timestamps

    @staticmethod
    def _extract_usage(result) -> dict | None:
        """Pull token counts + the resolved model off a Pydantic AI run result.

        Pydantic AI's usage carries the token counts (input/output + cache-read
        sub-details) but **not** OpenRouter's per-call cost — so the service
        prices the call from the pricing map using the resolved model name (e.g.
        `deepseek/deepseek-v4-flash`, from the response, not our `@preset/…` id).
        `cost_usd` is left None here; `usage.record` computes it. Best-effort: any
        shape mismatch yields None.
        """
        try:
            u = result.usage
            if callable(u) and not hasattr(u, "input_tokens"):  # older pydantic-ai
                u = u()
            model = None
            for msg in result.all_messages():
                name = getattr(msg, "model_name", None)
                if name:
                    model = name
            return {
                "input_tokens": getattr(u, "input_tokens", None),
                "output_tokens": getattr(u, "output_tokens", None),
                "cache_read_tokens": getattr(u, "cache_read_tokens", None),
                "cost_usd": None,
                "model": model,
            }
        except Exception:
            return None

    def summarize(
        self,
        subtitles: str,
        title: str,
        channel: str,
        lang: str = "english",
        description: str | None = None,
        comments: list[dict] | None = None,
        comment_count: int | None = None,
    ) -> tuple[str, dict, dict]:
        """Generate a summary of the video content.

        Runs one tool-less Pydantic AI request and returns
        ``(summary, topics, timestamps)``. Token counts + the resolved model are
        stashed on `self.last_usage` for the plugin to persist a cost row.

        Args:
            subtitles: The video subtitles text
            title: The video title
            channel: The channel name
            lang: Target language for the summary
            description: Optional video description for grounding context
            comments: Optional top viewer comments; adds "What Viewers Say"
            comment_count: The video's total comment count, if known (footer)
        """
        from pydantic_ai import Agent

        start_time = datetime.now()
        logger.info(f"Starting summarization for video: {title}")
        logger.debug(f"Summarization parameters - Language: {lang}")

        prompt = self.template.format(
            subtitles=subtitles,
            lang=lang,
            title=title,
            channel=channel,
            description_block=self._build_description_block(description),
            comments_block=self._build_comments_block(comments, comment_count),
        )

        self.last_usage = None
        try:
            result = Agent(self.model, name="summarize").run_sync(prompt)
            self.last_usage = self._extract_usage(result)
            summary = self.resolve_viewer_refs(result.output, comments, comment_count)

            duration = (datetime.now() - start_time).total_seconds()
            logger.info(f"Summarization completed in {duration:.2f}s")

            topics, timestamps = self.extract_topics_and_timestamps(summary)
            return summary, topics, timestamps
        except Exception as e:
            duration = (datetime.now() - start_time).total_seconds()
            logger.error(f"Summarization failed after {duration:.2f}s: {str(e)}")
            raise
