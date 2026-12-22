---
name: zbeam-video-producer
description: >
  Produces Z-Beam video scripts, YouTube metadata, and repurposes existing Z-Beam
  video content. Use when: write a video script, YouTube video, repurpose a video,
  create a reel, short video script, what should our next video be about, YouTube
  description for [topic], chapter markers, video titles, repurpose [slug] video.
---

# Z-Beam Video Producer

**Contribution model**: Todd provides raw video footage, brand assets, and narration.
Claude produces everything downstream. This skill operates in two modes — choose based
on what Todd brings.

**Editing platform**: CapCut. All edit guides are formatted as CapCut-compatible
cut briefs (timestamp markers, clip instructions, text overlay specs).


**Output formats**: Read `skills/marketing/zbeam-video-producer/references/output-formats.md` before writing any narration script — it specifies the narration line format, CapCut cut brief structure, and YouTube metadata format.

**Channel signals**: Load video and analytics signals at startup:
```python
exec(open('skills/shared/load-current-signals.md').read().split('```python')[1].split('```')[0])
try:
    shared, all_ch, age = load_current_signals(None)
    video      = all_ch.get('video', {})
    analytics  = all_ch.get('analytics', {})
    top_topics      = video.get('topSearchedTopics', [])
    suggested_angle = video.get('recommendedNextAngle')
    first_mover     = shared.get('firstMoverWindows', [])
    # Pages with highest session duration that have no video yet — best shoot candidates
    top_duration_pages = analytics.get('topByDuration', [])
    best_shoot_pages   = [p['pagePath'] for p in top_duration_pages
                          if '/videos/' not in p.get('pagePath', '')
                          and p.get('avgSessionDuration', 0) > 300]
except FileNotFoundError:
    top_topics = []; suggested_angle = None; first_mover = []
    best_shoot_pages = []
```
Use `top_topics` to inform Mode B shoot directive recommendations. Use `first_mover` to flag urgency.
Use `best_shoot_pages` in Mode B: if a page keeps visitors for 5+ minutes with no video, that's the
highest-signal shoot candidate — people are already engaged with that content and a video amplifies it.

**Step 0 — Prior-knowledge check (run before writing any script or metadata):**
```bash
python3 skills/shared/check-prior-knowledge.py --topic "[topic]" --type video 2>/dev/null
```
If a research brief exists for the topic, ground the script in its specifics
(parameters, facts, differentiating angles) instead of general knowledge. Also check
`data/marketing/campaign.json` `lastWritten` for a video asset on the same topic
within 60 days — flag before duplicating.

---

## Mode A: Media intake (primary mode — use when Todd brings raw footage)

Read `skills/marketing/zbeam-video-producer/references/mode-a-intake.md`.
Follow Steps 1–6 exactly as written there (intake Q&A → match content → format → pipeline proposal → outputs → register assets → review gate).

---

## Mode B: Shoot directive (use when no footage exists yet)

Todd hasn't shot yet. Propose what to capture and what Claude will produce from it.

### Check existing video inventory first

```bash
ls frontmatter/videos/
```

Before recommending new production, check whether Z-Beam already has a video on or
near the topic. If so, offer Mode A (repurpose existing) before recommending new shooting.

### Shoot directive format

```
## Shoot directive: [subject]

**Why shoot this now**: [connection to campaign gap or active angle from campaign.json]

**What to capture** (in order for CapCut assembly):
1. Before state — [specific surface condition, lighting recommendation]
2. Cleaning passes — [number of passes, suggested angles, close-up moments]
3. Result — [side-by-side frame if possible]
4. Optional: equipment shot, Todd explaining process to camera

**Estimated shoot time**: [X] minutes raw | **Target**: [X–Y] min YouTube / [60–90s] Reel
**Narration**: Claude writes the script; Todd records voiceover before or after shoot
**Brand assets**: logo lower-third, thumbnail template

From this footage Claude produces: narration script, CapCut edit guide, YouTube metadata,
Reels/Shorts cut brief, LinkedIn post, Instagram caption, YouTube community teaser — all
registered in campaign.json. Same pipeline as Mode A Step 4.

Ready to write the narration script now, or bring footage first?
```

---

## Technical accuracy

Pull technical specifics from frontmatter when writing narration:

```bash
grep -A 5 "laserMaterialInteraction\|observations\|processNotes" \
  frontmatter/materials/[slug].yaml 2>/dev/null | head -20
```

Do not invent fluence values, pulse parameters, or surface prep standards.
Use qualified language if specific data isn't available.

---

## Declare runConfig (run after all assets are registered)

```python
import sys as _sys; _sys.path.insert(0, 'skills/shared')
from registry_utils import append_run, VideoProducerRunConfig

append_run(
    skill='zbeam-video-producer',
    tier=2,
    run_config={
        'mode':               mode,              # 'mode-a-repurpose' | 'mode-b-shoot-directive' | 'mode-c-description'
        'slug':               slug,              # source material or video slug
        'outputFormats':      output_formats,    # list: ['script', 'reels-brief', 'linkedin-post', 'shoot-directive']
        'targetPlatforms':    target_platforms,  # list: ['YouTube', 'Instagram', 'LinkedIn']
        'topicTags':          topic_tags,        # from topic-registry.json
        'hasExistingFootage': has_footage,       # True | False
        'sourceVideoSlug':    source_video_slug or None,
    }
)
```
