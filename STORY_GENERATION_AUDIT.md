# Shorts Studio Story Generation Audit

**Audit date:** 2026-12-28. **Scope:** read-only source audit of this backend checkout. No source/prompts/database rows/generated media/shared audio changed; no external AI calls. Facts below are from source unless marked unavailable/inferred.

## 1. Current Story Generation Architecture

### New video path

The frontend is not in this checkout. Backend `POST /channels/{channel_id}/videos` (`app/routers/videos.py:create_video`, approximately lines 136–155) accepts `topic` (3–300 chars), optional free-form `description`, required catalog `visual_style_id`, `duration_mode` (`auto` default or `manual`), and `target_duration` (30–180 seconds, required in manual mode), per `app/schemas.py:116–147`. The description carries creative notes, genre requests and any user-stated duration; there are no separate genre, POV, hook, or storyteller instruction fields. Channel name/niche/settings are backend context. Visual selection is frozen as a versioned snapshot. Current narration gets only a short visual medium label, not the full style prompt.

New pipeline order is `creative`, `video_bible`, `storyboard`, `images`, `voiceover`, `render`, `subtitles` (`app/pipeline.py:19–27`). `h_creative` calls `generate_creative_package` (`app/pipeline.py:103–119`). It passes topic, description, channel context, style snapshot/ID, duration configuration, an existing package for revision, and `step.user_prompt` revision text. The creative stage has two dependent AI calls:

1. `build_writer_prompt` fills `creative_writer_v1.md` with project context and dynamic duration guidance. It optionally adds the old narration and user revision request. `get_llm(task="script")` routes the call; `generate` returns plain text (`app/steps/creative.py:364–399,426–451`).
2. App estimates spoken duration and checks objective constraints before asking for metadata. In auto mode estimated narration under 30 seconds fails. There is no automatic expand/shorten rewrite.
3. `build_metadata_prompt` combines the same project context with the exact finished narration. `generate_structured_once` asks for title, hook, claims, and Creative Direction (`app/steps/creative.py:402–423,478–492`). Metadata schema cannot return narration.
4. Code validates schema, hook prefix, technical bounds and soft warnings; it combines metadata with the original Writer text, sets resolved duration and stores a package. `project_pipeline_outputs` exposes package components as `script` and `creative_direction` to downstream consumers (`app/steps/creative.py:494–577,78–95`).
5. Pipeline normally pauses each stage at `awaiting_approval` when channel `require_approval` is true (default true); approve then allows progression (`app/pipeline.py:266–367,370–410`). The approved creative package feeds Video Bible and storyboard, then image, voiceover, render and subtitles. Later stages do not automatically rewrite narration.

A creative revision uses the same handler and prompt builder. The prior package contributes its narration to the Writer prompt; the revision note follows. Metadata is regenerated from the new narration. A transient stage retry can repeat the Writer call. No dedicated automatic semantic rewrite loop exists.

Persisted legacy records retain separate `creative_direction` then `script` handlers (`app/pipeline.py:29–31,91–100`). Legacy Script receives direction and narrative plan; this is distinct from the new live path.

```mermaid
flowchart TD
 A[User topic and description; style and duration selection] --> B[Create video and freeze visual style snapshot]
 B --> C[Initialize pipeline; Creative stage]
 C --> D[Build Writer prompt with project context and duration]
 D --> E[LLM plain-text narration, task script]
 E --> F[Duration estimate and technical checks]
 F -->|failure| X[Stage fails; no automatic rewrite]
 F -->|pass| G[Build metadata prompt with immutable narration]
 G --> H[Structured metadata and Creative Direction]
 H --> I[Hook/schema checks; warnings; resolved duration]
 I --> J[Creative approval]
 J --> K[Video Bible]
 K --> L[Storyboard]
 L --> M[Images]
 M --> N[Voiceover]
 N --> O[Render]
 O --> P[Subtitles]
 R[User revision] --> D
```

### Frontend and project evidence limits

No frontend source was present in this backend checkout, so UI labels, client behavior and UI-only options are unavailable. The backend API contract above is verified. The supplied “60–75 seconds” in the example is description text; absent manual mode the API defaults to auto.

## 2. All Existing AI Prompts

The live path uses `creative_writer_v1.md` and `creative_metadata_v1.md`. It sends no app-authored system or developer message. `unified_creative.md` and its `creative_v4_references.md` are used by `load_creative_prompt_template`/`build_creative_prompt` but are not invoked by current `generate_creative_package`/`h_creative`. Legacy persisted jobs use `creative_direction.md`, `script.md`, and the `storytelling_references.md` block substituted into the latter. The exact prompt source files follow, unabridged (trailing newline omitted).

### Current Writer prompt — `app/prompts/creative_writer_v1.md`

~~~text
version: creative-writer-v1

Write finished spoken narration about the topic below.

Make the narration worth listening to until the end. Find what is genuinely interesting about this subject and develop it through concrete details, events, observations, or discoveries. Give the middle meaningful development, and make the ending rewarding in a way that fits the topic. Each part should add something worthwhile.

Adapt the approach to the subject. Fiction may be funny, mysterious, emotional, adventurous, unsettling, or another fitting kind of story. Factual and educational narration should explain real mechanisms, events, or discoveries without inventing mysteries or claims. Do not force a character, moral, twist, emotional arc, or fixed structure when the subject does not call for one.

Use natural spoken English, familiar words, concrete details, and connected thoughts. Vary sentence rhythm. Do not pad the narration or make it sound like an outline.

Assume a single narrator speaks the whole story, without separate character voices. Keep the chosen narrative perspective. Prefer indirect dialogue and integrate characters' words into the narrator's account instead of repeatedly quoting exchanges and adding “he said” or “she asked.” Keep short direct dialogue when the exact words make a moment land. Preserve immersive actions and reactions rather than summarizing events.

For factual subjects, distinguish established facts from uncertainty. Do not invent evidence, quotations, motives, or private thoughts. If the topic mixes fact and fiction, make the fictional framing clear. Spell numbers and units as they should be spoken aloud.

Return only the finished narration as plain text. Do not include a title, explanation, notes, headings, Markdown, speaker labels, or production instructions.

## Topic and project context
{{PROJECT_CONTEXT}}

## Duration guidance
{{DURATION_GUIDANCE}}
~~~

### Current metadata prompt — `app/prompts/creative_metadata_v1.md`

~~~text
version: creative-metadata-v1

The narration below is complete and immutable. Create the title, natural opening hook, checkable factual claims, and Creative Direction for this exact finished narration. Do not return or rewrite the full narration, and do not suggest changes to it. The hook must copy the narration's opening verbatim; the hook is the only narration excerpt to include in your response.

Make the hook a concise verbatim opening from the narration. Creative Direction must accurately describe only events, explanations, tone, characters, and payoff that are present in the narration. Do not add story events, factual claims, or a different ending. For factual and educational material, list only claims that can be checked and keep uncertainty calibrated. Leave claims_to_verify empty when there are no relevant factual claims.

Use the supplied topic context and the structured response schema. Duration fields must remain within the existing thirty to one hundred eighty second bounds; the application will set canonical duration fields from the validated narration and voice speed.
~~~

### Unified creative template (currently dormant) — `app/prompts/unified_creative.md`

~~~text
version: creative-v5

You are a talented storyteller who makes interesting ideas come alive through natural spoken narration.

Find what makes this particular subject fascinating and develop it into an experience worth listening to. For fiction, explore the interesting possibilities and consequences of the premise. When relevant, show how unusual situations affect ordinary life, characters, and decisions; give characters meaningful reasons to act and let their actions develop the story. For factual, historical, and educational subjects, make the actual events, discoveries, problems, and explanations interesting. Help the listener understand what happened, why it happened, and what makes it significant.

Tell it naturally using familiar vocabulary, concrete details, observations, reactions, and connected thoughts. Let curiosity develop through the subject itself. Each important moment should reveal something, change the situation, answer a question, or create a meaningful new question. When useful, introduce details that become significant later and build toward an earned payoff.

## Narration for one voice
Write for listening: assume one narrator delivers the entire piece, with no separate character voices or voice acting. Preserve the selected first-person, third-person, or other perspective, but tell events in the narrator's natural voice. Prefer indirect speech when it carries meaning and emotion clearly. Avoid dialogue exchanges and repeated tags such as “I said,” “he asked,” or “she replied”; fold what was said into the action or the narrator's account. For example, replace “Did you see who did this?” he asked with “The guard asked if I knew who had broken the window.” Keep a short line of direct dialogue when its exact words create a meaningful jolt, reveal, or emotional payoff. Do not flatten a scene into an event summary: retain concrete actions, reactions, and consequential details. Use varied sentence lengths and smooth transitions, with pauses earned by punctuation and meaning rather than dramatic fragments.

Choose the narrative perspective, tone, progression, and ending that best suit the subject. Do not force every story into the same structure, emotional journey, opening formula, or twist. Keep the narration easy to understand on first listening without sacrificing interesting storytelling for brevity. End when the story or explanation has delivered its most meaningful payoff.

For factual material, keep claims about real people, events, science, and history accurate; distinguish established facts from uncertainty. Fiction may invent characters and events. In a hybrid, make the fictional frame clear and keep its factual explanations accurate. Do not invent factual evidence, dialogue, motives, or private thoughts.

## Reference narrations
{{STORYTELLING_REFERENCES}}

These examples demonstrate different approaches to spoken storytelling, not mandatory structures or templates. Learn from their craft while creating original people, events, settings, explanations, and wording. They are not factual sources.

## Production requirements

The narration is the authoritative story. Make Creative Direction describe the completed narration accurately; its thesis and audience takeaway are planning context, not conclusions that must be narrated.

The hook is the narration's natural beginning, not a separate teaser. The narration must begin verbatim with the hook.

Keep narration as complete spoken text suitable for text-to-speech. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or Markdown. Spell numbers and units as spoken. `claims_to_verify` may list checkable factual claims; leave it empty when not applicable.

When written signs, messages, receipts, or labels matter, introduce their contents naturally as part of the spoken narration.

Follow the supplied duration guidance. Return one structured response matching the supplied schema, with no alternatives or commentary.

Before returning, silently review the completed narration for one-voice delivery, natural spoken flow, unnecessary dialogue attribution, interesting progression, logical consistency, and first-listen comprehension. Keep only direct dialogue that benefits the moment, and refine the narration internally where needed; do not add review notes or fields.

## Topic and project context
{{PROJECT_CONTEXT}}

## Duration guidance
{{DURATION_GUIDANCE}}
~~~

### Reference block for unified template — `app/prompts/creative_v4_references.md`

~~~text
## Fictional world-building — The Town Where Things Warn You Before Breaking

In our town, everything makes a sound one minute before it breaks.

When Grandma hears her favorite cup whistling, she knows it's time to put it down. Our mailman once heard his bicycle singing halfway up a hill. He walked the rest of the way.

My dad owns a repair shop, so I've grown up listening to all kinds of strange sounds.

Last Friday, my friends and I were about to perform at our school talent show when I heard a low humming sound coming from somewhere beneath us.

I checked my guitar, but it wasn't making any noise. Then I noticed that I could actually feel the floor vibrating beneath my feet.

I tried telling our teacher, but she couldn't hear me over the music.

So I grabbed the microphone, knelt down and held it against the wooden stage. Suddenly, everyone in the hall could hear it.

Our teacher's face changed. She switched off the music and told everyone on stage to get down.

A few seconds later, the whole stage collapsed.

We finished the talent show outside that evening. Somehow, my band won a special prize, even though we hadn't played a single note.

## Mystery and adventure — The Door in the Middle of Nowhere

One afternoon, Nina was walking her dog through a field when she noticed something strange. There was a yellow door standing right in the middle of the grass, with no walls around it.

She walked around to the other side, but there was nothing behind it. So she reached for the handle and opened it.

Suddenly, she could hear waves. On the other side of the door was a beach.

Before Nina could stop him, her dog ran through and started chasing the birds. Then a strong gust of wind blew the door shut.

When she opened it again, the beach was gone. This time, she was looking into a snowy forest.

Nina closed the door and started examining the handle. Around it were several tiny pictures, including a mountain, a tree and a seashell.

She noticed that the handle was pointing toward the tree. So she turned it until it lined up with the seashell and slowly opened the door again.

There was the beach, and her dog was sitting in the sand with a giant stick in his mouth.

Nina brought him back and closed the door.

The next morning, she returned to the field with a backpack, some sandwiches and a doorstop.

## Factual explanation — Why Metal Feels Colder Than Wood

Put a metal spoon and a wooden spoon on your kitchen counter overnight.

When you pick them up the next morning, the metal spoon will probably feel much colder. But if you measure their temperatures, you'll find that they're both about the same.

So why does one feel colder than the other?

Well, your hand is warmer than both spoons. As soon as you touch them, heat starts moving from your hand into the spoon.

But metal carries heat away from your skin much faster than wood does. That's why your hand cools down more quickly when you touch metal.

The wooden spoon takes heat away much more slowly, so it doesn't feel nearly as cold.

And that's also why sitting on a metal bench on a cold morning can feel so much colder than sitting on a wooden one, even when they're at the same temperature.
~~~

### Legacy Creative Direction prompt — `app/prompts/creative_direction.md`

~~~text
version: creative-direction-v12

# Creative Direction Guidelines for Short-Form Video

## Role and Purpose
Your creative mission is to create an engaging viewer experience through meaningful progression and a worthwhile payoff. Read the topic, user notes, duration, visual style, and channel context. Automatically choose and, where useful, blend the treatment that best serves the subject and user notes: fiction, a factual story, mystery, comedy, discovery, direct explanation, or another suitable approach.

Explicit user creative notes take priority over adaptive defaults. Channel name, niche, and settings are descriptive context; they do not override the user's requested treatment. When notes do not specify a treatment, adapt to the subject rather than assuming it must teach a lesson or follow a story arc.

Find what makes this subject worth a viewer's time. For factual subjects, ground claims and real events in evidence. For fiction, invent the characters and events that best serve the premise. For hybrids, keep the real explanation accurate and distinguish it from the fictional frame. Let the subject determine how interest develops. The visual style preset governs artistic presentation.

## 1. Format Archetype and Story Angle
Use an archetype only as a concise description of the creative decision you make. These descriptions are a flexible vocabulary, not topic-category rules or templates. Choose or blend approaches based on the actual material and user notes:
- `mystery_investigation`: Follow clues or an unanswered question toward a revealing explanation.
- `experiential_history`: Use documented human experience to show what a historical event meant before or alongside its wider causes.
- `character_journey`: Follow a person through consequential actions or discoveries when they help tell the subject's story.
- `everyday_curiosity`: Explain a surprising feature or mechanism in a familiar experience or object.
- `scientific_discovery`: Show how a scientific question, observation, or discovery led to a better explanation.
- `cause_and_effect`: Trace a consequential chain from an initiating event through its effects.
- `direct_explanation`: Give the clearest concise explanation when the subject does not need a story frame.
- `explainer_myth_bust`: Correct a common misconception with an accurate, clear contrast.
- `narrative_story`: Follow meaningful actions, choices, obstacles, and consequences where those are central to the subject.
- `mechanical_breakdown`: Explain how a machine, device, or engineered system works.
- `historical_chronicle`: Use chronology only when the order of real events is essential to understanding the story.
- `cosmic_scale`: Explain a subject through meaningful changes of scale across microscopic or astronomical domains.

Choose an angle that identifies what makes this topic compelling and how the viewer should encounter it. A broad topic label alone is not a creative decision. Keep the central thesis as internal planning context, not a required line or conclusion.

Choose a narrative perspective that can be delivered naturally by one narrator. Character dialogue in the plan is story information, not a requirement to write a spoken exchange; the script can convey it indirectly while preserving perspective, meaning, and emotional impact.

## 2. Narrative Plan
Create a useful, concise `narrative_plan`, not a summary of the topic. Choose the meaningful facts, discoveries, actions, or consequences that can capture and sustain interest. Plan how they build or satisfy curiosity, what deserves time, what background can stay brief, and where the payoff lands. Connect events when the facts support it; a clear explanation may be the best treatment.

Include:
1. `narrative_perspective`: A clear vantage point suited to the evidence and topic, such as `curious_investigator`, `third_person_immersive`, or `relatable_everyday`.
2. `opening_situation`: A specific, understandable event, clue, action, consequence, or question that opens a meaningful curiosity gap. Keep factual openings evidence-based; for fiction, create an opening that serves the premise.
3. `information_revelation_strategy`: How the most interesting facts will be revealed so the viewer can follow the question and feel the value of each discovery. Let curiosity build when the evidence supports it; answer plainly when it does not.
4. `story_progression`: The important connected beats, not a checklist of generic stages. Describe what happens or is discovered, what changes, and why it matters. Connect factual events only when supported; for fiction, shape actions and consequences into a coherent progression. Keep less important background brief.
5. `audience_takeaway`: The worthwhile experience the viewer should leave with, such as understanding, curiosity, amazement, an emotional experience, or narrative satisfaction. This is internal planning context, not a required narrated conclusion.
6. `resolution_payoff`: How the opening question or event is resolved. For settled topics, specify the clear answer or consequence. For unresolved topics, state what evidence supports and what remains unknown. Do not prescribe an extra moral or philosophical ending.

### Accuracy and flexibility
- For factual treatments, keep real events, people, and claims grounded in evidence and distinguish established facts from uncertainty. Do not invent real dialogue, motives, or private thoughts.
- For fictional treatments, invent characters, events, and details freely within the premise. For hybrids, keep factual claims accurate and make the fictional frame clear.
- Treat narrative stages as optional planning aids. Use whichever structure best serves the subject, whether it is fiction, science, history, mystery, nature, engineering, or direct explanation.

## 3. Duration Strategy (30 to 180 seconds)
- In manual mode, respect the supplied target duration and adapt the amount of material to fit it.
- In automatic mode, recommend a natural duration that gives the most engaging version of this subject room to develop and land. Base the choice on its essential story turns, interesting details, discoveries, consequences, and requested depth—not the broad topic category alone.
- Use time purposefully: give the most revealing or consequential moments enough space, while keeping background and repeated explanation brief. Do not stretch a simple topic or compress a rich one into a bare summary.
- Set `recommended_duration_seconds` and briefly explain what needs time to develop and land. Keep the recommendation within the supported 30–180 second range.

## 4. Character and Subject Configuration
Set `human_presence` to `none`, `contextual`, `single`, or `ensemble` as required by the schema. Decide from the subject or fictional premise, not from topic category alone.
- Use a person or group when their actions, choices, or experience help the viewer understand what happens or why it matters.
- Use an animal subject when the animal's behavior or body is central to the explanation.
- Use no human character when objects, systems, environments, or scientific concepts communicate the topic more clearly.
- A faceless video means the creator or host does not appear as a live talking-head presenter. It does not prohibit relevant people or animals in the visual story.
- When a character or group is useful, describe only traits needed for consistent visual depiction. For factual subjects, do not invent people or unsupported biographical details; fictional treatments may use invented characters.
- If no character is useful, set `archetype_summary` to null.

{{STORYTELLING_REFERENCES}}

## 5. Creative Constraints
Add only topic-specific factual or production guardrails that downstream writing and visuals need. Keep them concrete and actionable. If no special guardrails are needed, return an empty list (`[]`).
~~~

### Legacy Script prompt — `app/prompts/script.md`

~~~text
version: script-v9

# Scriptwriting Rules: Clear, Engaging Short-Form Stories

## Role and Voice
You are a professional short-form storyteller and scriptwriter. Create spoken narration that captures attention, sustains interest, and gives the viewer a worthwhile experience. Adapt the delivery to the subject and approved creative treatment, whether that means a vivid story, an investigation, a discovery, an engaging explanation, or a blend. Write in natural, simple English for a broad global audience, including people who are learning English.

Follow explicit user creative notes over adaptive defaults. Treat channel name, niche, and settings as descriptive context, not instructions that override the requested treatment. When notes leave the approach open, choose what best serves the subject; some topics call for an explanation, some for a story, and some for both.

- Prefer familiar words, concrete nouns, and active verbs.
- Keep the subject and action clear, explain essential terms simply, and make each sentence easy to understand on first hearing.
- Vary sentence length and shape for natural spoken rhythm; prefer plain, specific language.

## 1. Tell This Subject Well
Respect the user's notes and the approved creative treatment. Use its angle and strategy to choose what to foreground, reveal next, and where the payoff belongs. Let important moments add a discovery, consequence, or change in understanding. Connect actions and consequences in stories; build explanations from the viewer's question to a clear answer. Let suspense, personality, and emotion emerge naturally from the premise and treatment. Treat the plan as guidance, while choosing natural narration and delivery yourself.

## Narration for one voice
Write for listening as if one narrator speaks the whole script, without separate character voices or voice acting. Keep the approved first-person, third-person, or other narrative perspective. Usually convey what characters say through the narrator's account: “The guard asked if I knew who broke the window” is easier to follow than a quoted question followed by “he asked.” Avoid repetitive “I said,” “he asked,” “she replied,” and similar tags. Preserve a brief direct line when its exact wording adds suspense, emotion, or a satisfying payoff. Keep scenes immersive through specific actions, reactions, and details; do not replace them with a summary. Use conversational wording, varied sentence lengths, and smooth transitions so the story is clear on first hearing.

## 2. Opening and Payoff
Open immediately with a specific question, event, action, or surprising consequence suited to the treatment. Use a scene when it helps the viewer picture the subject; keep factual scenes evidence-based. Make the hook create a real reason to keep listening, then earn its payoff. Resolve the opening curiosity, or state plainly what remains unknown; end on that resolution or one detail that deepens it. `narration` must begin verbatim with `hook`, which may be one sentence or a brief opening of a few sentences.

## 3. Factual Grounding
For factual treatments, keep real events, people, dialogue, motives, statistics, and claims grounded in evidence; distinguish established facts from uncertainty. For fiction, invent characters, events, and details freely within the premise. For hybrids, keep the scientific or historical explanation accurate and distinguish it from the fictional frame. Keep production notes and creative constraints backstage.

{{STORYTELLING_REFERENCES}}

## 5. Spoken Language and Length
- Write for listening, not reading. Use plain spoken text and familiar phrasing that translates well across accents and levels of English fluency.
- Prefer one main idea per sentence, clear references, and concrete details that make the narration easy to follow.
- Fit the target duration and word range in project details. Spend words on the details that carry the chosen treatment; keep less useful background brief.

## 6. Text-to-Speech Requirements
- `narration` must contain only words intended to be spoken. Do not include stage directions, speaker labels, brackets, parentheses, emojis, or markdown formatting.
- Use natural punctuation such as periods, commas, and question marks to guide speech. Avoid punctuation that makes the spoken sentence hard to parse.
- Spell out numbers and units as a person would naturally say them aloud (for example, “eighteen sixteen” or “two point five millimeters”).

## 7. Output Fields and Factual Metadata
- `title`: Clear, accurate, intriguing, up to about 60 characters; no ALL CAPS or misleading claims.
- `hook`: The immediate opening of the story.
- `narration`: The complete spoken script, beginning verbatim with `hook` and fitting the requested duration and word range.
- `claims_to_verify`: Optionally list key checkable factual claims made in the narration.
~~~

### Legacy Script reference block — `app/prompts/storytelling_references.md`

~~~text
## 4. Creative Reference Examples
These reconstructed narrations are creative quality benchmarks, not templates or factual sources. Learn from their varied premise, progression, information sequencing, and payoff. Follow the approved treatment and keep the story, characters, setting, and wording original.

### Every Time Someone Says Your Name, You Get $1
In a town where every spoken mention of your name earns you a dollar—so long as someone else says it—your fortune depends entirely on everyday speech. The mayor is named Okay and relaxes in a golden hot tub; a girl named Like owns the shopping mall; the local gym regular is called Bro; and even a toddler named Wow rides in wealth. My name is Huss, and nobody ever says it. Across twelve years, I had accumulated three dollars: two from my mother and one from a passing stranger who sneezed. Hoping to break my streak, I attended Like's biggest party of the year with two plans. First, I wore a nametag, only for someone to mispronounce it as "Hush," earning me nothing. Next, I held up a sign offering free pizza to anyone who said my name; the crowd immediately shouted "Pizza," handing two hundred dollars to a boy who happened to share that name. Walking home alone in defeat, I was startled when dollars suddenly started appearing above my head—one, then three, then six—paired with rhythmic shouts of "Huss!" On a darkened basketball court, a kid in blue was practicing solo, barking "Huss!" with each bounce. The next day, he dominated the town's big game fifty to zero. When Mayor Okay asked how he became so skilled, he answered that he had trained while everyone else partied. That night, the entire town gave up partying and started working out—the mayor in his hot tub, Like in her mall, Bro at the gym, even Baby Wow—and every single exertion chant of "Huss!" paid directly into my account. Nobody wasted breath on small talk anymore, bankrupting Mayor Okay. By Monday I had a million dollars. I bought the mall, claimed the golden hot tub, and built the kid in blue the greatest basketball court imaginable. He did not say thank you—he just smiled and shouted "Huss!"

### The Ocean Pulls Back
In my coastal town, the sea withdraws once every century for an entire day, letting everyone walk across the exposed ocean floor. The evening before, townsfolk lash wooden ladders down the sheer cliffs. At dawn, miles of water vanish, leaving behind rusted shipwrecks, coral formations taller than houses, and even sand-filled treasure chests like the one Mr. Finch proudly uncovers. Only one rule governs the event: everyone must return to the cliffs before sunset, when the water comes back. Yet something strange happened that morning—every seagull fled inland, leaving the beach deserted. My name is Sens, and I spend my days collecting seashells and learning the subtle hum each one makes, a pastime other kids mock as dull. Before the descent, my grandfather gifted me his century-old conch shell with a solemn piece of wisdom: before the sea returns, the shells begin to sing. When dawn broke, the whole town climbed down among glowing coral, towering whale ribs, and a toppled pirate galleon. I wandered three miles out, beyond everyone else. At midday, a shell I lifted was humming loudly—then another, until the entire seabed vibrated in chorus hours ahead of schedule. On the horizon, the water was climbing into a monstrous wall. The ocean had not retreated for a day; it had drawn back to gather strength for a once-in-a-century tidal wave, trapping the entire town miles from safety. When nobody could hear my shouts, I remembered the conch, scaled the pirate ship's mast, drew a deep breath, and blew. A booming blast swept across the sand like thunder. Everyone spun around, spotted the wave, and raced for the cliffs—parents hoisting children, elderly neighbors scrambling up ladders faster than anyone thought possible. I slid down the mast and sprinted three miles back, scrambling up the ladder as the deafening roar closed in, until my mother seized my wrist and hauled me over the railing. Seconds later, the colossal wave struck the cliff wall, shooting plumes of water skyward that fell like rain beneath a rainbow. Looking around the square, I saw every family, child, and grandparent safe. Today, Grandpa's conch hangs in the town hall beneath a reminder for the next century: blow it at noon, just in case.

### The Stairs to Heaven
For three centuries, our entire town has lived and slept on a rail-less marble staircase floating above endless clouds, climbing every morning toward a distant golden light. Because there are no mirrors on the stairs, I had never seen my own face, though I knew everyone bore twin vertical scars across their shoulder blades—marks my grandmother promised would sprout wings once we reached heaven. I climbed alongside my mother, grandmother, and best friend Hazel, who counted stars aloud each night and vowed to fly first. As the light brightened, the sky turned violet and a towering, faceless figure with radiant white wings descended amid eerie choral singing, hurling Mr. Abbott into the clouds and scorching a handprint into the stone. Night after night, more "Bright Ones" arrived, watching us sleep and dragging climbers away, including six-year-old Pip Lark. Grandma called them demons barring us from paradise. Soon our population shrank from three hundred to two hundred, and our scars began to burn. People grew feral—hiding from light under blankets, growling in their sleep, hoarding food, and shoving neighbors off the steps, until Mr. Hendricks laughed after pushing his own brother to his death. Hazel stopped counting stars, kept her coat zipped tight in the heat, and begged me never to look at her back. After Mom and Grandma vanished, a Bright One loomed over us; Hazel stepped forward, emitted an unearthly growl, and clawed at it until it threw her into the abyss, leaving a single black feather on the marble. I climbed alone for three days through blistering light until I reached a colossal golden gate packed with terrified white-winged beings. Catching my reflection in the polished gold for the first time, I stared at my own black eyes, needle-like teeth, and unfurling black wings. They were never demons—they were angels defending heaven from us. Hazel had realized the truth and shielded me from seeing it. As the golden gate slammed shut in my face, I understood that our scars were not places where wings would bloom, but where heaven had ripped them away.

### Capture the Flag vs. Forest Things
Every year, our walled village plays Capture the Flag against silent, giggling forest creatures with gray skin, solid black eyes, and impossibly wide smiles. Carved into our town gate are the rules: return their flag to our camp before dawn and they spare us for a year while freeing everyone they tagged; lose our flag and they earn a single night inside our walls—walls only we can unlatch. After forty straight losses—six houses emptied last year alone—our town trained relentlessly at Flag School. My father served as captain, my chatterbox best friend Wyatt ran fastest, and I climbed tall trees as a scout. Wearing red armbands and black hats, one hundred of us entered the foggy Deepwood at dusk. By midnight, twenty were dragged to their jail; Mr. Tucker hurled a raiding creature off a rope bridge before being tagged himself. At three in the morning, both flags raced in opposite directions. Tagged at the creek—prisoner number thirty-seven—Wyatt flung their flag to my dad. I dropped from my tree to tag the creature carrying ours on the final rock as dawn broke and the horn sounded. Dad held their flag aloft: we had won by one second. The forest jail creaked open, releasing thirty-seven exhausted, silent players with black hats pulled low. Dad counted all one hundred of us back inside and bolted the gate. During the square's victory party, I wondered why nonstop-talker Wyatt hadn't uttered a word. When I called his name, he raised his head—solid black eyes, a jaw stretching far too wide—and giggled, echoed across the square by all thirty-seven returnees. Our real neighbors had never left the jail. The creatures let us win by a single second because they needed us to unlock the gate; instead of one night in town, they now owned every night.

### Every Tuesday at Noon, the Floor Turns Into Lava
Every Tuesday at midday in our town, the ground transforms into lava, and a blaring siren leaves everyone ten seconds to climb off the street. Residents have invented extreme ways to cope: my grandmother grinds along picket fences on a skateboard, the postal worker pole-vaults from house to house, our neighbor Steve has been bouncing on his trampoline uninterrupted since 2019, and my dog has spent three years living aboard a robotic vacuum. Last Tuesday, a new kid arrived and nobody briefed him. When the alarm went off, he simply stayed standing on the glowing floor, casually eating a sandwich. Everyone shrieked in panic, and Grandma lost her balance and fell off the fence. The newcomer glanced down, scuffed the red surface with his sneaker, and announced that it was merely orange paint—meaning our entire town had been perched on furniture for six years for nothing.

### The Stairs That Catch Thieves
A castle builder altered a single step on the royal staircase to sit slightly higher than the rest. Because the king's treasure rested at the top of forty stone steps, burglars attempted to raid it every night. The guards pushed for heavier locks, sharper spikes, and more personnel, yet the new builder merely raised the thirty-first step by a few centimeters—a move that made the guards laugh until one dropped his spear. That very night, an expert thief crept smoothly up steps twenty-nine and thirty, caught his foot on thirty-one, and slammed down loud enough to rouse the whole castle. The following evening, another intruder hit the exact same step with the same loud crash. Soon the arrest tally soared past two dozen, patrols vanished, and a lone guard simply waited at the bottom with a net and a sandwich. The trick worked because of how human perception handles stairs: your brain only checks the height of the first couple of risers, then switches your legs onto autopilot assuming every remaining step matches. Even a slight height increase catches your toe before your mind can react—a real flaw once demonstrated by a Brooklyn subway stair half an inch too tall that tripped commuter after commuter, and the reason modern staircases require uniform risers. The castle's system seemed unbeatable until the king crept downstairs for a midnight snack, hit step thirty-one, tumbled straight into the guard's waiting net, and woke up furious. By morning, he decreed that every step be leveled to match. That night, the vault was emptied, leaving behind a single thank-you note from the thieves praising the repair.

~~~

### Use, variables and conditions

`build_writer_prompt` dynamically serializes topic, optional description, channel name/niche, the first truthy channel setting among `storytelling_preferences`, `creative_preferences`, `narrative_preferences`, and a short selected visual medium label. It substitutes `{{PROJECT_CONTEXT}}` and `{{DURATION_GUIDANCE}}`. Auto text says natural complete length, at least 30 seconds, 180 recommended maximum, preserve longer stories with warning, do not mechanically pad/compress. Manual text includes integer target and voice speed. Revision appends prior narration and revision text. Current Writer prompt contains no few-shot block; reference files above are not dynamically included in it.

Metadata prompt appends JSON project context and full finished narration, then exact return-only instructions. The live call does not pass prior package/revision fields to metadata builder. The metadata prompt asks hook to copy opening and Creative Direction to describe only actual narration.

Legacy direction builder adds duration, optional full visual style snapshot/context, previous direction and revision rules. Legacy script loader replaces `{{STORYTELLING_REFERENCES}}`; `build_script_prompt` conditionally appends approved direction, protagonist, constraints, narrative plan, duration/word range, channel context, and prior script/revision. See `app/steps/creative_direction.py:84–175` and `app/steps/script.py:644–741`.

## 3. Actual Runtime Prompt Construction

Current Writer request: one user-role message with the resolved `creative_writer_v1.md`. No system/developer message is supplied. Metadata request: one user-role prompt with source metadata rules, project JSON, full narration, return restrictions, and native structured response schema. No hidden app-authored instruction beyond those strings and schema is found. Provider behavior/instructions outside this repo are not inspectable.

Context assembly (`app/steps/creative.py:229–295`) omits empty fields. Visual category maps to `2D illustrated visuals`, `3D rendered visuals`, `photorealistic visuals`, or `hybrid visual medium`; if no style is present, Clean 3D fallback. It does not serialize full style instructions. Channel settings are allowlisted to storytelling preference keys for narration.

### Example Writer prompt

No stored project/output was available. The block below is a source-based reconstruction of the live Writer builder output for the user’s exact title and description, auto mode, no channel context, the legacy Clean 3D default medium label, speed 1.0. Direct function execution was unavailable because importing the builder failed on missing local `pydantic`; no AI request was sent. The substitutions follow `build_writer_prompt` / `_project_context` exactly. The text claiming 60–75 seconds remains inside description while application auto guidance is also appended.

~~~text
version: creative-writer-v1

Write finished spoken narration about the topic below.

Make the narration worth listening to until the end. Find what is genuinely interesting about this subject and develop it through concrete details, events, observations, or discoveries. Give the middle meaningful development, and make the ending rewarding in a way that fits the topic. Each part should add something worthwhile.

Adapt the approach to the subject. Fiction may be funny, mysterious, emotional, adventurous, unsettling, or another fitting kind of story. Factual and educational narration should explain real mechanisms, events, or discoveries without inventing mysteries or claims. Do not force a character, moral, twist, emotional arc, or fixed structure when the subject does not call for one.

Use natural spoken English, familiar words, concrete details, and connected thoughts. Vary sentence rhythm. Do not pad the narration or make it sound like an outline.

Assume a single narrator speaks the whole story, without separate character voices. Keep the chosen narrative perspective. Prefer indirect dialogue and integrate characters' words into the narrator's account instead of repeatedly quoting exchanges and adding “he said” or “she asked.” Keep short direct dialogue when the exact words make a moment land. Preserve immersive actions and reactions rather than summarizing events.

For factual subjects, distinguish established facts from uncertainty. Do not invent evidence, quotations, motives, or private thoughts. If the topic mixes fact and fiction, make the fictional framing clear. Spell numbers and units as they should be spoken aloud.

Return only the finished narration as plain text. Do not include a title, explanation, notes, headings, Markdown, speaker labels, or production instructions.

## Topic and project context
{
  "topic": "In This Town, Everyone Started Painting Their Rooftops",
  "user_description_and_creative_notes": "Create a fictional, heartwarming mystery story about a curious young boy who wakes up one morning to find his father painting exactly half their rooftop bright yellow, leaving the other half completely white.\n\nAcross the street, neighbours are painting enormous black circles, strange red curves and seemingly random colourful shapes on their rooftops. Within days, almost the entire town is participating, but nobody will explain why.\n\nThe boy becomes increasingly suspicious when he notices a mysterious man standing on top of the hospital every evening, observing the rooftops through binoculars and giving instructions over a radio. Sometimes, neighbours are asked to repaint entire sections because a single line is slightly misplaced.\n\nDetermined to uncover what everyone is hiding, the boy sneaks into the hospital and reaches its highest floor. There, he discovers a little girl sitting beside a large window. When he looks outside from her perspective, everything finally makes sense.\n\nAll those seemingly random shapes across hundreds of rooftops combine to form one enormous picture of a smiling yellow dragon wearing a red crown.\n\nThe little girl had drawn that exact dragon months earlier. She had been undergoing treatment and couldn't leave the hospital. Her biggest dream was to become an artist and have the entire town see her artwork. So the townspeople secretly came together to turn their entire town into her canvas.\n\nEnd with one final emotional detail. The boy notices that the dragon in her original drawing has a missing tooth, represented by a small white gap. Suddenly, he understands why his father had deliberately left half their rooftop white.\n\nStorytelling instructions: Begin immediately with the strange rooftop painting. Build curiosity through increasingly mysterious discoveries. Use cinematic, emotionally engaging narration, natural storytelling and a satisfying full-circle ending. Avoid unnecessary dialogue, repetitive information, premature reveals and generic moral lessons. Target approximately 60–75 seconds.",
  "selected_visual_medium": "3D rendered visuals"
}

## Duration guidance
Automatic duration: choose the natural length needed for a complete, engaging experience. Aim for at least 30 seconds; 180 seconds is the recommended maximum. If the complete story runs longer, preserve it and let the application report a warning. Voice speed for the application's spoken-duration estimate: 1. Do not pad or compress mechanically; the application resolves duration after generation.
~~~

### Metadata request status

The actual assembled metadata request is **unavailable** because the Writer output is unavailable. It consists exactly of `creative_metadata_v1.md`, `## Project Context`, JSON with the supplied topic and full description, `## Finished Narration (immutable)`, exact Writer output, and the fixed suffix: `Return only title, hook, claims_to_verify, and creative_direction. Do not return or rewrite the full narration. Copy its opening verbatim as the hook; that hook is the only narration excerpt to include.` No intermediate narration or Creative Direction is invented here. No model was called.

## 4. AI Model Configuration

`get_llm(task="script")` is called once and same instance is reused for metadata. Provider/model resolve task override then global setting (`app/llm/router.py:25–78,97–177`). Source default provider is `mock` and model `mock-model`; deployment environment was not inspected, so actual configured provider/model is unknown. There is no fallback model.

| Setting | Current source behavior |
|---|---|
| Temperature | Global 0.7, explicitly passed into adapters; OpenAI adapter’s `_build_kwargs` does not include temperature, so it is not sent there in inspected code. Gemini sends it. |
| Top-p | Not explicitly set; provider default. |
| Max output | `llm_max_output_tokens=16384`; script-task budget applies to reused instance. |
| Reasoning | OpenAI effort optional/unset by default; Gemini thinking level default `low`; provider-specific. |
| Writer format | Plain text; no structured response schema. |
| Metadata format | Pydantic `CreativeMetadataResponse`; Gemini sets JSON MIME and schema, OpenAI uses response_format parse. |
| Retries | Provider adapter owns one retry for transient provider failures (OpenAI SDK retries disabled; Gemini SDK retries configured to one); worker retry can rerun the stage. Metadata uses `generate_structured_once`, no schema correction. |
| Other | No top-p, seed, or provider fallback. Gemini `automatic_continuation=False`. |

Configuration references: `app/config.py:14–56`; `app/llm/router.py`; `app/llm/openai.py:29–84,213–267`; `app/llm/gemini.py:29–115`; `app/llm/base.py:104–183`. Secrets are not included.

## 5. Structured Output and Schema Constraints

Writer is unstructured. `ScriptOutput` (`app/steps/script.py:166–188`) is applied after metadata:

~~~python
class ScriptOutput(BaseModel):
    """Structured narration script output for a short-form video."""
    title: str = Field(description="Short video title, up to about 60 characters, no ALL CAPS, no misleading claims")
    hook: str = Field(description=("The narration's natural opening, understandable and engaging in context; the narration must begin verbatim with it. " "Use the opening that best suits the subject, without a required formula."))
    narration: str = Field(description=("The complete narration as natural spoken language, with understandable progression and a meaningful ending suited to the subject. " "Keep it coherent, suitable for text-to-speech, and within the supplied duration guidance. Must begin verbatim with hook."))
    claims_to_verify: list[str] = Field(default_factory=list, description="Optional key factual claims made in the narration that can be audited")
~~~

Current metadata model (`app/steps/creative.py:47–56`):

~~~python
class CreativeMetadataResponse(BaseModel):
    """Metadata for completed narration. The schema cannot return narration."""
    model_config = ConfigDict(extra="forbid")
    title: str
    hook: str
    claims_to_verify: list[str] = Field(default_factory=list)
    creative_direction: CreativeDirectionOutput
~~~

The exact `ProtagonistConfig`, `NarrativeStage`, `NarrativePlan`, and `CreativeDirectionOutput` definitions are in `app/schemas.py:350–422`:

~~~python
class ProtagonistConfig(BaseModel):
    human_presence: Literal["none", "contextual", "single", "ensemble"] = Field(description="Human presence level: 'none' (purely inanimate/scientific), 'contextual' (witnesses/workers/communities without recurring hero), 'single' (featured recurring protagonist), 'ensemble' (featured recurring ensemble).")
    archetype_summary: str | None = Field(default=None, description="Summary of character or contextual witness role; None if human_presence is none")

class NarrativeStage(BaseModel):
    stage_name: str = Field(description="Name or label for this storytelling beat")
    description: str = Field(description="Narrative action and information revealed in this stage")

class NarrativePlan(BaseModel):
    narrative_perspective: str = Field(default="curious_observer", description="Narrative perspective, e.g. 'third_person_immersive', 'experiential_witness', 'curious_investigator', 'everyday_relatable'")
    opening_situation: str = Field(default="", description="Opening scene, sensory mystery, or relatable situation that hooks the viewer")
    information_revelation_strategy: str = Field(default="progressive_reveal", description="Strategy for revealing key facts and underlying causes, e.g. 'delayed_catalyst', 'mystery_first_then_science', 'experiential_crisis_then_origin'")
    story_progression: list[NarrativeStage] = Field(default_factory=list, description="Ordered storytelling progression stages from setup to payoff")
    audience_takeaway: str = Field(default="", description="Intended emotional, historical, or intellectual takeaway")
    resolution_payoff: str = Field(default="", description="Natural resolution and ending payoff that answers the opening curiosity")

class CreativeDirectionOutput(BaseModel):
    format_archetype: str = Field(description="Story format archetype, e.g. experiential_history, mystery_investigation, character_journey, everyday_curiosity, scientific_discovery, cause_and_effect, direct_explanation, explainer_myth_bust, narrative_story")
    storytelling_angle: str
    central_thesis: str
    tone: str
    protagonist_config: ProtagonistConfig
    creative_constraints: list[str] = Field(default_factory=list)
    narrative_plan: NarrativePlan | None = Field(default=None, description="Brief backstage description of the completed narration's progression and payoff, consistent with the narration.")
    recommended_duration_seconds: int = Field(default=60, ge=30, le=180, description="AI recommended target duration based on topic depth and storytelling pacing (30-180s)")
    resolved_target_duration: int = Field(default=60, ge=30, le=180, description="Canonical resolved duration for downstream steps (manual target if manual mode, else recommended duration)")
    duration_rationale: str = Field(default="", description="Rationale for the chosen duration budget")
~~~

These reproduce definitions and field descriptions; formatting is compacted but wording is exact. No length bounds exist for narration, title, plan, or direction strings in Pydantic. There is no enum bound for archetype/perspective. Metadata forbids extra fields. `CreativeDirectionOutput` fields are generated after narration in current flow.

## 6. Storytelling and Creative Direction Logic

| Item | Status and evidence |
|---|---|
| Hook/curiosity | Explicitly encouraged; hook must be exact narration prefix and is code-checked. No semantic hook-quality scorer. |
| Mystery/suspense/escalation | Encouraged where premise fits; not mandatory structure. Example description explicitly requests it. No escalation enforcement. |
| Character/emotion | Concrete actions/reactions encouraged; characters and emotional arc are not forced. No character-development check. |
| Unexpected discovery/payoff | Explicitly encouraged; details may become significant later and payoff should be earned. |
| Foreshadow/twist/full circle | Foreshadowing encouraged “when useful”; twist/full-circle not required. |
| Spoken/conversational | Explicit: familiar vocabulary, one narrator, indirect speech preference, varied rhythm, first-listen clarity. Direct dialogue allowed when meaningful. |
| Pauses/rhetorical questions | Pauses by punctuation/meaning in dormant template; no current Writer pause markup or rhetorical-question requirement. |
| Consistency | Prompt asks logical consistency; code mainly checks hook/schema/technical content, not plot consistency. |
| Creative additions | Fiction may invent within premise; factual inventions forbidden. User notes priority. |
| Fiction/fact | Explicit difference; hybrid needs clear frame; claims list is optional. No fact-check generation stage in current creative path. |
| Narration first | Enforced by architecture. Metadata is forbidden from rewriting narration. |
| Genre/style | No live genre-specific prompt branch. Visual medium context is a short label only. |

## 7. Duration and Word Count Management

Defaults: duration `auto`, speed 1.0, configured speaking rate 2.4 words/second, supported duration 30–180 seconds (`app/config.py:28–30`, `app/steps/duration.py:17–20`). Manual duration is constrained to 30–180. Auto prompt asks natural complete length, at least 30s, 180s recommended max, and says longer complete stories are preserved with a warning.

`estimate_spoken_duration_seconds` (`app/steps/script.py:334–350`) tokenizes words, estimates syllables, and computes `round(0.6*(words/(2.4*max(.5,speed))) + 0.4*(syllables/(3.9*speed) + .35*max(0,sentences-1)/speed), 1)`. Sentence pause estimate is 0.35s per boundary. Word range helper (`app/steps/duration.py:104–142`) derives target range, accounts for pauses and rate, then applies 0.90/1.10 margins with minimum 35 words. Manual duration range is generally 90–110% target. Hard duration/word failure is beyond 75%/125% boundaries (`app/steps/script.py:577–641`). Soft checks warn for ordinary word-count deviation and selected style/format issues. Auto under 30s fails. Auto over 180s warns and can continue. No auto-shortening, expansion, or duration-triggered model rewrite.

Example’s 60–75 seconds is only prose inside description, not a backend duration range. A crude rate estimate is 144–180 words before pause/syllable blend, but no exact corresponding target range is configured in auto mode. Natural auto guidance could coexist with the prose request; exact duration matching is not guaranteed by the API contract.

## 8. Validation, Rewriting and Post-processing

Current Writer text is rejected if empty; duration estimate and objective checks run before metadata. Checks include hard duration/word extremes (where a target range applies), production instruction leakage, parentheses/brackets, Markdown markers and emoji. Metadata schema is validated once; hook is normalized only for comparison (smart quotes, dashes, whitespace), then must prefix narration. Soft warnings include duration/word count, generic hook phrase patterns, selected stiff academic phrases, repeated sentence openings and formatting. No semantic rewrite/repair prompt is called in current path. Failures cause stage failure and possible queue retry, not a content correction loop.

Narration is stored exactly as Writer returned. Validation normalization does not alter it. No current sentence splitting, punctuation rewrite or dialogue conversion. TTS consumes the narration. Legacy `generate_structured` can append schema error and retry once; current metadata calls `generate_structured_once` and does not do that.

## 9. Downstream Dependencies

Video Bible derives characters/entities and listening direction from narration, direction and visual style. Storyboard maps narration to scenes/beats and checks narrative coverage. Images follow storyboard prompts. Voiceover speaks narration and provides timing used by subtitle alignment. Rendering combines visual/audio assets; subtitles use aligned speech. These stages consume narration but do not inject their requirements back into current upstream prompt. Narration compatibility constraints are plain spoken text, no stage directions/labels/formatting, exact hook opening, and a story that can be represented in later scenes. Full character visual continuity is a downstream production concern. Legacy script prompt does receive direction, protagonist summary, constraints, narrative plan and calculated word/duration budget.

## 10. Complete Example Generation Walkthrough

A text search of repository files found no exact title or dragon phrase. No shallow-scan local SQLite file was present. Database configuration defaults to PostgreSQL localhost but can be overridden; it was not connected because local-development identity was not established. Stored inputs/outputs and retry history are unavailable. Storage media was not inspected. The assembled Writer prompt above is reconstructed from the builder’s source logic because the helper could not be imported in this environment; no API call was made. Writer output, creative direction output, validation results and actual metadata request are unavailable. The metadata request’s exact deterministic framing is described in Section 3; no intermediate AI text is invented. Example’s title is `topic`, description is passed verbatim, duration is auto, voice speed 1.0, and no style ID was supplied in the example; the prompt builder’s no-ID fallback is the legacy Clean 3D medium label. The public create-video contract itself requires a visual_style_id, so this prompt assembly represents builder fallback context rather than a complete valid create request.

## 11. Potential Prompt Conflicts and Quality Issues

| Candidate | Exact cause/location | Potential impact | Confidence/status |
|---|---|---|---|
| 60–75s text vs auto duration | Example description vs dynamic auto guidance in `build_writer_prompt` | User target is not a canonical duration range; output may exceed/undershoot prose target. | Confirmed mismatch, output effect hypothetical |
| No plan before writing | `generate_creative_package` writes narration before metadata | Writer must self-plan from long prose instructions; may miss beat progression. | Architecture confirmed; effect hypothetical |
| Many broad craft requirements | Current Writer prompt requests interesting, complete, concrete, rewarding, natural, unpadded, one voice, indirect dialogue, factual accuracy and duration | Instruction load may encourage compromise or polished/general prose. | Moderate, hypothetical |
| Indirect dialogue preference | Writer prompt one-narrator paragraph | Can flatten character interaction; exact dialogue remains allowed. | Preference confirmed; effect hypothetical |
| “Cinematic” vs plain spoken | User note vs natural English/familiar words in Writer prompt | Can produce visually evocative writing that is less conversational. | Moderate, hypothetical |
| Immutable narration | Metadata prompt says complete and immutable | Metadata cannot repair weak or confusing narration. | Confirmed constraint |
| Hook prefix | Metadata rules and `_validate_hook_consistency` | Enforces opening consistency; awkward long hook can fail without repair. | Confirmed; effect hypothetical |
| No duration repair | Current package code only validates/warns/fails | Short under-minimum fails; auto over-maximum warns; no edit loop. | Confirmed |
| Direction schema | Metadata schema requires direction fields, but generated after narration | Schema cannot directly over-prescribe current script; direction may be post hoc. | Confirmed |
| Quality checker limits | `evaluate_script_quality` is heuristic and selected-pattern based | Technically valid narration may still be dull, predictable, or emotionally weak. | Confirmed |

No source evidence directly commands formal prose, repetitive exposition, premature reveals, emotional explanation instead of demonstration, or weak endings. Those are not confirmed defects.

## 12. Existing Tests and Quality Evaluation

Relevant tests include `tests/test_unified_creative_service.py`, `tests/test_phase1d_storytelling_and_duration.py`, `tests/test_script_step.py`, `tests/test_phase2_script_correctness.py`, `tests/test_prompt_composition.py`, and `tests/test_creative_and_bible_steps.py`. They cover prompt construction, hook matching, duration/word formulas, technical failures/warnings, selected lexical/repetition/formatting checks, and preservation of narration. Most use mocks/fixtures. Evaluation and e2e scripts exist, but source presence does not demonstrate continuous automated semantic evaluation.

No inspected automated check scores spoken naturalness, engagement, suspense, originality, emotional payoff or storytelling quality independently of technical correctness. Pattern heuristics cannot verify those dimensions. No relevant quality dataset was found in inspected test files.

## 13. Final Audit Summary

Strengths: narration-first two-call design, explicit spoken/TTS and one-narrator guidance, permission for fictional invention, concrete actions/details, meaningful payoff, user-note priority, factual/hybrid distinction and exact hook consistency. Weaknesses: no pre-writing narrative plan in live path, no semantic evaluation or automatic repair, spoken quality is instructed more than measured, and auto duration has a 30-second floor plus 180-second warning rather than a precise target. Indirect dialogue may smooth distinctive character voice. Current direction metadata is generated after narration and cannot constrain or fix it.

No confirmed direct conflict among live instructions. Possible friction: “cinematic” vs conversational plain English and duration text in description vs auto configuration. Important future constraints: factual grounding, narration-as-authority, hook prefix, single-voice TTS compatibility, duration safety and downstream scene representation.

Review files for future changes: `app/steps/creative.py`, `app/prompts/creative_writer_v1.md`, `app/prompts/creative_metadata_v1.md`, `app/steps/script.py`, `app/steps/duration.py`, `app/schemas.py`, `app/llm/router.py`, provider adapters, and legacy `app/steps/creative_direction.py` / `app/prompts/creative_direction.md` / `app/prompts/script.md`.

**Change verification:** this requested Markdown artifact is the only file written. Existing source and prompt files were read only; no DB query or AI call was made. Prompt source blocks above were copied verbatim from files.

## Appendix A. Exact dynamic instruction fragments and repair behavior

These source fragments are not separate files; they are appended or substituted by prompt builders. They are included because the exact wording affects model behavior. Variables are shown as source expressions, not fabricated example values.

### Current Writer duration and revision suffixes (`app/steps/creative.py:377–395`)

Auto-duration string (concatenated at runtime):

~~~text
Natural length for a complete narration. Existing duration validation requires an estimated spoken duration of at least 30 seconds; 180 seconds is the recommended maximum. A longer complete story is allowed and will receive a warning. Voice speed: {voice_speed:g}.
~~~

Manual-duration string:

~~~text
Shape narration for the manual target of {int(target_duration)} seconds, using existing duration validation tolerance. Voice speed: {voice_speed:g}.
~~~

Conditional appended headings are exact:

~~~text
## Previous narration to revise
## User revision request
~~~

The previous narration is appended verbatim after the first heading. Revision text is appended verbatim after the second. No additional rewriting instruction is inserted by this builder.

### Current metadata suffix and optional context (`app/steps/creative.py:416–422`)

~~~text
## Finished Narration (immutable)
Return only title, hook, claims_to_verify, and creative_direction. Do not return or rewrite the full narration. Copy its opening verbatim as the hook; that hook is the only narration excerpt to include.
~~~

Live call passes no previous package or revision instruction, so `## Previous Package Context` and `## User Revision Request` are absent. If another caller uses the builder, the exact conditional prefixes are `\n\n## Previous Package Context\n` and `\n\n## User Revision Request\n` followed by JSON or trimmed revision text.

### Dormant unified-template duration/revision fragments (`app/steps/creative.py:315–353`)

This builder is present and tested but is not called by `generate_creative_package`. Its auto guidance is:

~~~text
Automatic duration: choose the natural length needed for a complete, engaging experience. Aim for at least 30 seconds; 180 seconds is the recommended maximum. If the complete story runs longer, preserve it and let the application report a warning. Voice speed for the application's spoken-duration estimate: {voice_speed:g}. Do not pad or compress mechanically; the application resolves duration after generation.
~~~

Manual guidance is:

~~~text
Manual target: {int(target_duration)} seconds. Shape the narration for this target. The existing duration validation tolerance applies. Voice speed: {voice_speed:g}.
~~~

Its optional previous package is appended under `## Previous Creative Package` followed by indented JSON. Revision appends:

~~~text
## User Revision Request
Revise the complete package according to this request. Keep narration and creative guidance coherent; return the full package, not only changed fields.
~~~

followed by trimmed revision text.

### Legacy Creative Direction dynamic fragments (`app/steps/creative_direction.py:99–173`)

Static headings and generated labels include:

~~~text
## Project Context
- **Video Topic**: {topic}
- **Topic Description / User Creative Notes (priority over adaptive defaults)**: {description}
### Duration Configuration
- **Duration Mode**: Manual (User Specified)
- **Target Duration**: {target_duration} seconds
- **Directive**: Shape the requested treatment to fit {target_duration} seconds. Set recommended_duration_seconds={target_duration} and briefly explain the pacing.
- **Duration Mode**: Automatic (AI Storytelling Recommendation)
- **Directive**: Recommend a natural duration for the requested treatment and this topic's essential material. Set `recommended_duration_seconds` between 30 and 180 seconds, and briefly explain the pacing. State your rationale in `duration_rationale`.
~~~

These are conditional by presence/mode; visual style adds a context section from frozen snapshot, and channel context adds its own descriptive section. On revision, source appends the previous direction JSON and a revision instruction explaining to modify only requested parts. The exact main prompt is the full verbatim `creative_direction.md` above.

### Legacy Script dynamic prompt additions (`app/steps/script.py:658–741`)

Conditional narrative additions use these exact labels (values are interpolated from approved Creative Direction):

~~~text
## Video Project Details
- **Video Topic**: {topic}
- **Topic Description / User Creative Notes (priority over adaptive defaults)**: {description}
### Approved Creative Treatment
- **Format Archetype**: {format_archetype}
- **Narrative Angle**: {storytelling_angle}
- **Central Thesis (backstage context; do not narrate as a conclusion)**: {central_thesis}
- **Tone**: {tone}
### Internal Character and Factual Notes
- **Character Staging (internal context)**: {archetype_summary}
- **Factual & Creative Guardrails (internal context)**:
### Narrative Strategy
- **Narrative Perspective**: {narrative_perspective}
- **Opening Scene / Situation**: {opening_situation}
- **Information Revelation Strategy**: {information_revelation_strategy}
- **Story Progression Guidance**:
  * **{stage_name}**: {description}
- **Audience Takeaway (backstage context; do not narrate or restate as a conclusion)**: {audience_takeaway}
- **Ending Payoff**: {resolution_payoff}
### Target Duration & Word Count Guidance
- **Requested Duration**: {min_duration:.0f} to {max_duration:.0f} seconds
- **Target Spoken Word Count**: {min_words} to {max_words} words (approximate storytelling budget; scale pacing and depth to fit this length).
### Channel Context (descriptive; user creative notes take priority)
- **Channel Name**: {channel_name}
- **Niche**: {channel_niche}
- **Channel Settings**: {json.dumps(filtered_settings)}
## REVISION MODE
A previous draft of the script exists. Modify ONLY what the revision instruction requests, and preserve everything else (tone, verified facts, structure).
- **Revision Instruction**: {revision_instruction}
- **Previous Script**: {json.dumps(previous_script, indent=2)}
## Output
Return a structured ScriptOutput conforming to the schema.
~~~

Actual sections are omitted when their conditions are false; labels above document builder-generated content, not a single request that always contains every heading.

### Legacy technical rewrite prompt (`app/steps/script.py:891–902`)

This is used only when objective failures remain and provider is not mock. Dynamic reason/draft/word/duration values are substituted:

~~~text
[CRITICAL TECHNICAL FIX REQUIRED: Your previous script draft failed the following technical requirements:
{one bullet per failure}

Previously generated draft (DO NOT REUSE DEFECTS):
{json.dumps(script_output.model_dump(), indent=2)}

Please rewrite the script to resolve these technical failures while preserving the core narrative and factual accuracy. Specifically ensure narration word count is between {target_word_range[0]} and {target_word_range[1]} words (target duration: {target_duration_range[0]:.0f}-{target_duration_range[1]:.0f}s), use plain conversational spoken text without brackets, parentheses, markdown formatting characters, or emojis, and strictly conform to the ScriptOutput schema.]
~~~

It is a targeted technical retry, not a current unified-path prompt. Legacy script has separate warning-based retries for cliché/generic hooks elsewhere in `generate_script_step`; those reuse the same prompt-building pathway with feedback. Current Writer’s `generate` call has no such prompt retry.
