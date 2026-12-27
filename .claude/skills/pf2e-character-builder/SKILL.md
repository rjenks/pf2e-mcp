---
name: pf2e-character-builder
description: Collaboratively build a Pathfinder 2e Remastered character with a user, using the pf2e-mcp tools for all rules lookups, prerequisite checks, and math. Use whenever the user wants to build, level up, or validate a PF2e character.
---

# Building a PF2e character with pf2e-mcp

This skill is the conversational playbook for the `pf2e-mcp` tools. It does not
contain rules content itself -- PF2e content changes on a near-weekly cadence
via errata, and the whole point of the `rules_*` / `build_*` tools is that
they're regenerated from the current official data, so they're a better source
of truth than recalled training knowledge. **Always call a tool instead of
answering a rules or eligibility question from memory.**

## Tool namespaces

- `rules_*` (`rules_search`, `rules_get_entry`, `rules_related`, `rules_explain`,
  `rules_data_version`, `rules_list_variant_rules`,
  `rules_list_subclass_option_groups`, `rules_list_subclass_options`): general
  reference lookup, independent of any character. `rules_search_aon` searches
  Archives of Nethys live for what isn't ingested; `rules_sql` is a read-only
  fallback for a question no other tool can express.
- **A name can belong to several entries.** `rules_get_entry` returns the one a
  player chooses ("Shield Block" the feat, not the creature ability) and lists
  the rest in `other_matches`; pass `pack` or an id for one of those.
- **To compare classes**, read `mechanics` in `rules_get_entry` of each: every
  proficiency rank by the level it is reached at, class features by level,
  spell slots, and what a subclass changes. `build_list_classes` stops at 1st
  level.
- **To find options by trait, pass `traits`**, never a trait name as the search
  text: a weapon's grapple trait is not in its description. `build_list_equipment`,
  `build_list_available_feats`, `build_list_available_spells` and `rules_search`
  all take it, keep only entries with every trait listed, and return each
  entry's traits. "Weapons with grapple" is `build_list_equipment(item_type="weapon",
  traits=["grapple"])`; "class feats with the stance trait", whoever can take
  them, is `rules_search(type="feat", category="class", traits=["stance"])`,
  and `min_level`/`max_level` narrow that by level.
  A `note` in the result means a trait matched nothing or the list was cut short.
- `build_*` discovery and math (`build_list_ancestries`, `build_list_backgrounds`,
  `build_list_classes`, `build_list_available_feats`,
  `build_list_ability_boost_options`, `build_list_skill_increase_options`,
  `build_check_prerequisite`, `build_validate_build`,
  `build_calculate_derived_stats`, `build_get_level_up_choices`,
  `build_list_available_spells`, `build_list_equipment`): everything that
  answers "what can this character do".
- `build_character_*` (`build_character_schema`, `build_validate_character`,
  `build_character_at_level`, `build_fetch_pathbuilder`,
  `build_import_pathbuilder`, `build_export_pathbuilder`,
  `build_save_character`, `build_edit_character`, `build_retrain_choice`,
  `build_render_character_sheet`): the character _file_
  -- its shape, its validity, saving it and changing it, conversion in
  and out of Pathbuilder, and the printable sheet.
- `pfs_*`: Organized Play adventure lookup, Earn Income and chronicle
  validation. A Society character's chronicles live in the character file's
  `organizedPlay` block, not in a log of their own.

Every tool with a `character` parameter takes the document itself or the path
to its file. Passing the path saves repeating the whole document each call.

## The character file

**A character is one YAML file and you edit it in place.** Not a JSON blob you
carry in your head across the conversation -- save it early with
`build_save_character`, as soon as ancestry, background and class are settled,
and pass its path from then on. After that:

- `build_edit_character` makes each change as it is decided: a choice at a
  level (`set_choice`), an item (`set_item`), the current level or any other
  field (`set` with its path). Pass the file as `character` and as
  `output_path`. It checks the file, not the rules.
- `build_retrain_choice` swaps a choice the character has already made, by the
  retraining rules.
- `build_save_character` with `overwrite=True` replaces the whole file, for a
  change too big for edits. What the new document leaves out is gone, so start
  from the file as it is now.

All three keep the comments and layout of what doesn't change. You don't need
a shell or file access for any of it.

    characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml

The folder is the character's name, ancestry and class -- each section
PascalCase, the sections joined with hyphens, so a hyphen always means a
section boundary and a two-word name never looks like one.

Everything else about that character lives in the same folder: rendered sheets,
chronicle scans, a portrait. The portrait can be stored as a standalone image
file (e.g. `AshKordun.jpeg`, named in `identity.portrait`) or embedded directly into that field
as a base64 data URI (`data:image/jpeg;base64,...`).

**Portrait Aspect Ratio & Defaults**: Sheet rendering reserves a **9:16 portrait space** on Page 1.
The renderer uses `object-fit: contain` so images of any aspect ratio scale cleanly within
the reserved 9:16 area without cropping, clipping, or distortion. With no `identity.portrait`,
the sheet uses an image it finds in the folder it is written to, then a generic portrait by class,
if that file exists (`characters/generic-spellcaster.jpeg` for spellcasters such as Wizard, Cleric,
Druid, Sorcerer, Bard, etc., or `characters/generic-melee.jpeg` for martial or unknown classes).

**Call `build_character_schema` before writing your first one** -- the schema carries a description on every field and is the actual specification, not this document.

Four things about the format change how you work:

- **The plan is the source of truth and state is derived from it.** The file
  records the _choices_ made at each level from 1st to 20th and nothing about
  their consequences -- no proficiency ranks, no Hit Points, no attribute
  scores. `build_character_at_level` replays the plan and computes those. So
  never write a derived number into the file, and never ask the user to
  re-state one.
- **A plan may run past where the character is.** `identity.currentLevel` says
  how far they have actually got; everything above it is intent. Recording a
  20th-level plan for a 3rd-level character is the point of the format, not an
  overreach -- but say which is which when you present it.
- **Rules content is referenced by slug**, from the `slug` field on any
  `rules_*`/`build_list_*` result -- `soul-warden-dedication`, not "Soul Warden
  Dedication". A name is ambiguous ("Spirit Familiar" is two different feats)
  and the validator rejects one where a slug belongs.
- **Reasoning is a field, not a separate document.** See step 12.

Two settings are _not_ in the file and must be held across the conversation and
passed explicitly, because they describe the table rather than the character:
`pfs_legal_only` on `build_validate_build`, and `include_legacy` on
`rules_search` and the `build_list_*` tools that browse options (defaults to
`False`, Remaster-only -- pass `True` for the whole rest of the build once the
user asks for legacy content, don't ask per call).
Variant rules _are_ in the file, at `build.variantRules`, and every tool given
the character document reads them from there. Pass `variant_rules` only for a
character that isn't in that format: a list you pass is used instead of the
file's, not added to it.

## Conversational flow

0. **State the defaults up front, once, and offer to customize -- don't
   interrogate the user with a checklist before they've even picked a
   concept.** Pathbuilder itself exposes a large options panel (variant
   rules, legacy/remastered content toggles, Mythic, Automatic Bonus
   Progression, Legacy GMG variants, and a pile of app-level settings this
   project has no equivalent for) -- asking through all of that up front is
   exactly the friction to avoid. Say something like: _"I'll default to
   Remaster-only content, no variant rules, and not PFS-restricted unless
   you tell me otherwise -- want to keep those defaults, or customize
   anything first?"_ Only drill into specifics (which variant rule, PFS
   yes/no, legacy content yes/no) if the user actually says they want to
   customize. This covers three independent preferences, all held across
   the conversation and threaded into every relevant tool call for the rest
   of the build (see "Tool namespaces" above for which calls take which):
   - **Legacy content.** Default `include_legacy=False` (Remaster
     content only). If the user wants legacy included, switch to `True` for
     the rest of the build. Worth knowing before it comes up: `False`
     hides a lot more than old-terminology/alignment-era stuff -- about
     half of backgrounds and a good share of ancestries are legacy-flagged
     simply because they haven't been individually reprinted for the
     Remaster yet, not because they've been retired, so if a concept the
     user wants doesn't turn up under the default, that's worth mentioning as a reason to check with
     legacy content included rather than concluding it doesn't exist. A
     search or list by name says so itself in a `note` that names the legacy
     entries it left out.
   - **Variant/optional rules.** Default none. If the user wants to
     customize, call `rules_list_variant_rules(category=
'character-building')` and offer the list -- most commonly Free
     Archetype and/or Ancestry Paragon, but the full list also includes
     Automatic Bonus Progression, Proficiency without Level, Gradual
     Attribute Boosts, Stamina, Mythic Characters, and Level 0 Characters.
     Free Archetype, Ancestry Paragon and Gradual Attribute Boosts are
     enforced through `build_get_level_up_choices` and
     `build_validate_build`; Proficiency without Level and Stamina through
     `build_calculate_derived_stats` and the sheet. If Automatic Bonus
     Progression, Mythic Characters or Level 0 Characters is chosen, say
     plainly that you'll track it by hand rather than the tools doing it for
     you. Record the choice in `build.variantRules`; the schema has no value
     for the last two, so put those in `notes[]`.
   - **Pathfinder Society legality.** Default not PFS-restricted (a home
     game). If the user says this is a PFS-legal build, pass
     `pfs_legal_only=True` to every `build_validate_build` call from here
     on, and treat its PFS warnings as real signal -- but say clearly, the
     first time it comes up, that this is a **best-effort heuristic**
     (common rarity = legal, uncommon = `needs_access` unless a class
     feature or feat on record grants it, rare/unique = flagged restricted,
     plus a small hand-curated override list), **not** an authoritative
     read of Paizo's Character Options page. For anything flagged, and any
     choice the build hinges on, look the option up with `rules_search_aon`
     and read its `pfs` value: Standard needs no boon (only access, if it is
     uncommon or rarer), Limited and Restricted do, even for a common option.
     Don't let a "legal" result read as a guarantee.

   If the user changes their mind on any of these mid-build, that's a
   backtrack -- see step 9 below.

1. **Concept before mechanics.** Before calling any discovery tool, ask what
   kind of character the user has in mind -- playstyle, theme, party role,
   or "surprise me." Don't front-load a wall of ancestry/class options before
   you know what they're going for; use their answer to pick a sensible
   `filter` argument for `build_list_ancestries` / `build_list_backgrounds` /
   `build_list_classes` rather than dumping the full list.

2. **When the user asks to optimize/min-max/build the strongest version of a
   character -- not just "a character" -- research a build-around before
   touching mechanics.** Once the class (or a short class list) is known
   from step 1, spend a pass identifying the specific feature, feat chain,
   or subclass option (a hybrid study, doctrine, bloodline, muse, etc.) the
   rest of the build should anchor around, before working through ancestry/
   background/feats level by level. Prefer real player-written optimization
   guides over reasoning from raw feat text alone or from recalled training
   knowledge -- per this project's CLAUDE.md, start from the class guides
   indexed by Zenith Games' "Guide to the Guides"
   (https://zenithgames.blogspot.com/2019/09/pathfinder-2nd-edition-guide-to-guides.html)
   via `WebFetch`, and treat RPGBOT with more skepticism than other sources
   rather than defaulting to it. This matters for two concrete reasons, both
   hit for real building a Magus in this project's own history:
   - **A build-around anchors every downstream choice so they reinforce
     each other; picking feat-by-feat in isolation produces a pile of
     individually-fine choices that don't.** (A Starlit Span Magus's
     ancestry, key ability, weapon, and skill investment should all serve
     the ranged-Spellstrike-plus-Recall-Knowledge combo once that combo is
     the anchor -- not get decided independently level by level.)
   - **A guide surfaces synergies a feat-by-feat rules read can miss**,
     especially where this project's own tooling has gaps (see Known
     limits) -- a real Magus guide would likely flag `Magus's Analysis` as
     a strong, commonly-recommended pick, which is exactly the feat a
     `build_list_available_feats` bug once silently hid from a
     from-scratch, guide-free build (see this project's GitHub issues).

   Once a guide points at a specific feat/feature/combo, **verify it still
   exists and is still legal against this project's own data**
   (`rules_search`/`rules_get_entry`/`build_check_prerequisite`) before
   committing -- a guide can be pre-errata, pre-remaster, or simply wrong
   about current game state; this project's ingested data is the current
   source of truth for _legality_ even when a guide is the better source
   for _strategy_. Present the build-around to the user as part of the
   concept conversation, so they can redirect before mechanics start rather
   than discovering the anchor after the fact.

3. **One major decision at a time.** Walk ancestry -> heritage -> background ->
   class -> attribute boosts -> skills -> feats, in that order (it's the order
   the boosts/prerequisites actually depend on). Don't ask the user to pick
   five things in one message.

   **A source that grants two boosts (ancestry's two free boosts, a
   background's "X-or-Y plus one free" pair) can never put both on the same
   ability -- each boost from that source must land on a different ability.**
   This is a real, repeated failure mode, not a hypothetical: it's been
   corrected by the user three separate times across different builds,
   most recently when a background's "Strength or Constitution, plus one
   free" pair was about to be spent as Strength twice to argue one
   background was more Strength-efficient than another (it wasn't -- both
   backgrounds can put exactly one boost into Strength, since the free
   boost is unrestricted in either case). Don't reason about which
   ability a background/ancestry's free boost "should" hit from memory or
   in a table -- call `build_list_ability_boost_options(character,
source=...)` for that source, record the chosen ability in that
   level's `attributeBoosts` in the plan immediately, then call it again for
   that same source's second boost before offering it -- the second call
   will correctly exclude whatever the first one just used. This applies
   separately per source (ancestry's pair, background's pair, the 4 free
   boosts at character creation, and again at every 5th-level boost
   milestone) -- a later source can still boost an ability an earlier
   source already touched (e.g. class key ability landing on the same
   ability ancestry already boosted, exactly how Str reaches +4 at 1st in
   a typical Str-primary build), it's only _within_ one source that a
   repeat is illegal.

   **Say attribute modifiers, never scores: `+4`, not `18`.** The Remaster
   works in modifiers -- Player Core starts each modifier at +0, a boost adds
   1 to it and a flaw subtracts 1 -- and every rule that consumes an attribute
   reads the modifier. The 10-to-20 score is legacy notation that survives
   because Pathbuilder's export stores it. The character file records boosts,
   not scores, so there is nowhere for a score to hide in it -- a Pathbuilder
   _export_ still carries the `abilities` dict, and that is the file format, so
   don't "fix" it there. Keep scores out of everything you say to the user. See
   AGENTS.md.

   Two things this makes harder to get wrong. **Boost arithmetic:** in
   modifiers a boost is simply +1, with the sole exception that an attribute
   at +4 or higher needs two boosts to advance -- no 18-threshold special case
   to forget mid-table.

   **Half-steps only matter at 20th.** A boost that doesn't move the modifier
   looks wasted, but below 20th it is half a step that completes at the next
   milestone -- and it gets there one milestone _sooner_ than an even score
   would, so it is usually good. Only at 20th is there nothing left to
   complete it. Don't tell a mid-career character their odd score is a
   mistake; `build_validate_build` deliberately reports this at 20th alone.

   When a 20th-level array does have a half-step, **redirect the 20th-level
   boost** -- it is the one with no later milestone to complete it, and moving
   an earlier boost instead delays a primary attribute for five levels for no
   gain at the finish. The exception is worth checking: if the redirect target
   is something the character actually uses (Constitution for hit points, not
   Strength on an archer), taking it at 15th buys five levels of benefit and
   may be worth the delay.

4. **Read the class's initial proficiencies from the data, and don't write
   them into the file.** As soon as class is chosen, call `build_list_classes`
   (filter to that class name) and quote its `hp`/`perception`/`fortitude`/
   `reflex`/`will`/`trained_skills`/`attacks`/`defenses` fields (ranks are
   0/2/4/6/8 for untrained to legendary) -- don't recall them. Replaying the
   plan applies them, so none of it belongs in the character file. This is a
   real, previously-hit failure mode, not a hypothetical: a build was hand-
   constructed with Champion's Will save as trained when it's actually
   expert, and only caught several turns later when cross-checked against
   Archives of Nethys. `trained_skills` can also hold a `choice` ("trained in
   X **or** Y", e.g. Fighter's Acrobatics-or-Athletics) and a `conditional`
   skill set by a subclass or deity. Both are on top of the free picks. Ask
   the user for the choice and record it as a `skillTraining` choice at 1st
   level like the free picks. The `conditional` skill is applied by itself once
   the subclass or `build.deity` is recorded.

   **`trained_skills.additional` is not the number of free skill picks.**
   Every class adds the character's Intelligence modifier to it, as
   `trained_skills.additional_formula` says ("2 + Intelligence modifier").
   Once the 1st-level boosts are set, take the finished count from
   `build_get_level_up_choices` at level 1
   (`unlocks.additional_trained_skills.total`) before asking the user for
   their picks. `build_validate_build` warns when too few skills are
   trained, but get the count right the first time.

5. **Use discovery tools, don't reason about eligibility yourself.** When
   presenting feat choices, call `build_list_available_feats` with the
   character's current state rather than recalling which feats "seem" legal.
   Its response has two buckets:
   - `available`: prerequisites confirmed met. Present these normally.
   - `unconfirmed`: at least one prerequisite couldn't be auto-verified
     (~6% of prerequisite texts are too free-form to parse). Present
     these separately and say plainly that they need manual double-checking --
     use `rules_get_entry` on the feat to show the user the actual prerequisite
     text so they can judge for themselves. Never quietly upgrade an
     `unconfirmed` feat to look like a confirmed one.

6. **Group large option lists thematically**, don't paste raw arrays. If
   `build_list_available_feats` returns 40+ available feats, cluster them by
   what they do (offense/defense/utility/skill-boosting) in your own words
   rather than listing all 40.

7. **Read and understand the traits on every feat, item, and spell before
   recommending it -- a name and a damage die are not enough to know
   whether something is actually good.** A previously-hit failure mode: a
   level-10 "fully optimized" Magus was equipped with a Composite Longbow
   purely on "biggest die, best range" reasoning, without reading its
   traits. Two things only the traits reveal: `propulsive` adds half your
   _Strength_ modifier to damage -- worthless on a Dex-based build with
   Str +0, making the Composite version pure wasted gold over a plain
   Longbow; and Longbow/Composite Longbow both carry `volley 30`, a -2
   penalty to attack rolls against anything within 30 feet, which taxes
   the character's entire core combat action (Spellstrike) every time a
   fight closes to ordinary combat range -- exactly the situation a
   Shortbow (no Volley) avoids at the cost of one damage step. Neither
   problem is visible from the item's name, level, or price. Before
   recommending a feat, spell, or piece of equipment as part of an
   "optimized" build, pull its full entry (`rules_get_entry`, or the
   `traits` array already present on a `rules_search`/`build_list_equipment`
   result) and reason through what each trait actually does mechanically
   -- action-economy traits (`reload`, `manipulate`, `concentrate`),
   conditional-penalty traits (`volley`, `propulsive`, `nonlethal`),
   and interaction traits (`attack`, `incapacitation`, `finesse`) all
   change whether something is actually good for _this_ character, not
   just whether it sounds good. This applies to every recommendation, not
   only weapons -- a spell's or feat's traits are exactly as load-bearing
   as an item's.

8. **Validate before locking anything in.** After the character has a full
   set of level-1 choices (or after any level-up), call `build_validate_build`
   -- passing `pfs_legal_only` per step 0's answer -- before treating the build
   as final. Surface `errors` as blocking ("this needs to change before we
   continue") and `warnings` as "worth double checking" -- don't silently
   ignore either.

9. **Backtracking re-runs discovery, it doesn't hand-patch one field.** If the
   user changes an earlier decision (e.g. swaps ancestry after already picking
   feats), don't just edit `build.ancestry` and leave stale choices in place --
   re-run `build_list_available_feats`/`build_check_prerequisite` against the
   changed character to see what's still valid, and flag anything that no
   longer qualifies via `build_validate_build`.

   Check `dependsOn` before changing anything. A choice recorded as depending
   on the pick being removed has just lost its reason to exist, and
   `build_validate_character` reports it -- that is what the field is for.
   Mark a swapped slot `status: retrained` and move the old pick into
   `alternatives` with a note, rather than deleting the history.
   `build_retrain_choice` does this for a feat, a skill increase or a trained
   skill: it checks the retraining rules, records the history, and reports
   which later choices the swap breaks.

10. **Derived stats are always computed, never eyeballed.** Use
    `build_calculate_derived_stats` for AC/saves/Perception/skills/HP/class DC/
    spell DC/Strikes rather than doing the arithmetic yourself -- PF2e's
    untrained-vs-trained proficiency stacking is easy to get subtly wrong.

11. **Leveling up**: call `build_get_level_up_choices` for the target level
    to see what actually unlocks (feat categories/counts, skill increases,
    attribute boosts, auto-granted class features, plus any
    `variant_rule_notes`) before asking the user what they want. Don't assume every level looks the same, and
    don't assume a plain "1 ancestry feat at 1/5/9/13/17" schedule if Ancestry
    Paragon is active, or that level 2/4/6/... only grants a normal class
    feat if Free Archetype is active. `spell_slots` there says which slots
    and cantrips the level adds.

12. **Write the reasoning into the file as you go, not afterwards.** The
    `note` on each choice is where a build's argument lives. This used to be a
    separate markdown document written at the end; it is a field now, and
    writing it at the moment of the decision is both easier and more honest
    than reconstructing it later.

    What goes in a `note` is **why this pick, for this character** -- what it
    combines with, what it is instead of, what breaks without it. What does
    _not_ go in is what the feat does: that is in the rules database, it will
    be re-read from there whenever a sheet is rendered, and a copy in the
    character file goes stale at the next errata.

    Three neighbouring fields carry the rest of the argument:
    - **`alternatives`** on a choice: options considered and rejected, each
      with a note. The reason a build did _not_ take the obvious feat is
      exactly what gets re-litigated when it is picked up again months later.
    - **`dependsOn`**: earlier picks this one relies on. "The dedication is
      only here to reach Combat Grab at 4th" is the single most common thing a
      build's prose says, and as a field it becomes checkable: Combat Grab's
      `dependsOn` names the dedication. The validator catches a dependency on a
      pick that was retrained away, and one on a pick taken at a later level
      than the choice needing it. Record it on the later pick only; what a pick
      enables is found by searching.
    - **`role`** (`keystone`, `core`, `support`, `prerequisite`, `filler`,
      `flexible`): what the pick is doing for the build. Use it sparingly --
      it earns its place by marking the two or three picks that cannot change
      and the ones that can, and a build where everything is a keystone has
      said nothing.

    Longer argument that is not about one pick -- how a turn works, why one
    subclass beat another, what the build does against an on-level boss --
    goes in `notes[]` as headed markdown. Narrative goes in `story`:
    `backstory`, `introduction` (written to be read aloud to a new party),
    `roleplaying`, `appearance`. The sheet prints each pick's `note` beside
    it, and `story`, `notes[]` and `openItems` on its last pages. Pass
    `story_pages=False` for a sheet that others will read, unless the user
    wants them to have the backstory, the hooks and the open questions.

    **Tactical quick-reference cards (`quickReference`)**: Combat flow reminders,
    action economy budgets ("One Action Left", "Open the Round", "Follow a Hit"),
    reaction triggers, and critical specialization summaries go in
    `quickReference`. Always author this section catered to the character's
    active `identity.currentLevel`.
    - **Use dynamic interpolation tokens instead of hardcoded numbers**:
      e.g. `{athletics}`, `{intimidation}`, `{dc:class}`, `{dc:spell}`,
      `{save:fortitude}`, `{dc:fortitude}`, `{modifier:str}`, `{ac}`, `{hp}`,
      `{speed}`, `{level}`. Tokens resolve dynamically at render time against
      the replayed stats, so numbers never drift out of sync when gear or
      proficiency changes.
    - **Keep it maintained as the character levels up or retrains**: When
      advancing `identity.currentLevel`, review `quickReference` to ensure
      the tactical reminders reflect the character's newly available feats,
      stances, reactions, and combos.
    - **Level gating is automatic**: `build_render_character_sheet`
      renders `quickReference` pages when generating a sheet for the active
      `currentLevel`, and omits it when previewing other levels.

    **Notes about the _tools_ do not go in the character file at all.** A
    calculator that got something wrong or a gap in the rules data belongs in
    this repo's GitHub issues, where it can be fixed and closed. See AGENTS.md.

13. **Validate the file, not just the build.** `build_validate_build` checks
    the _rules_ -- prerequisites, feat budgets, skill caps.
    `build_validate_character` checks the _file_: schema conformance, plan
    levels in order and covering the current level, no two boosts from one
    source landing on the same attribute, every slug resolving to a real
    entry, dependencies that still point at something. Run both. Findings from
    the second name the offending field as a JSON pointer, so fix what it
    points at rather than guessing.
    Every subclass choice the class has made by now belongs in
    `build.subclasses`, under its choice-group tag (`cleric-doctrine`, not
    `doctrine`); both validators warn about one that is missing or misfiled.
    A class archetype's dedication is the 2nd-level class feat, always.

14. **Sheets and exports are outputs, generated on demand.** Nothing needs
    storing per level any more:
    - `build_render_character_sheet` takes a `level`, so one file produces the
      sheet the character had at 1st, has now, or will have at 20th. Write it
      into the character's own folder. Where the plan doesn't record the gear,
      coins and spells of another level, its sheet has those of `currentLevel`,
      and its attack, AC and damage numbers include them: `warnings` says so,
      and so should you.
    - `build_export_pathbuilder` produces a Pathbuilder file at any level, for
      when the user wants to open the build in Pathbuilder or Foundry. Offer
      it; don't write one by default.
    - `build_import_pathbuilder` goes the other way, for a build the user made
      in Pathbuilder first (`build_fetch_pathbuilder` gets it by the id in the
      user's Export -> JSON link; the id is per account and returns the
      character exported last, so check `_fetched`, or pass the file as
      `character` to have them compared). Read its `_import` block: it
      reports names that resolved to nothing, proficiencies it had to state outright
      because the plan could not reach them, attributes that disagree with
      their own boost list, Hit Points the plan doesn't account for
      (`hit_point_mismatch`), names it read as another entry (`renamed`), what
      it could only keep as a note (`not_imported`), and
      subclass choices the export does not name (an
      animist's apparitions) -- ask the user for those. It is a report on the
      conversion, not part of the character, and `build_save_character` leaves
      it out.

    **End with the character saved.** Call `build_save_character`, or
    `build_edit_character` with an `output_path`, for the last changes; settle
    any error in the `issues` it returns, and tell the user the `saved_to` path.
    A document that is only in the conversation is lost with it.

    **Do not write a companion `.md`.** That document existed because the
    Pathbuilder format had nowhere to put a plan or a reason. Both now have
    fields, and a second file would drift from the first.

## Known limits (say so, don't paper over them)

- `build_calculate_derived_stats` includes only the bonuses that always apply.
  Mark worn armor `worn` and an item with the invested trait `invested`, or it
  gives nothing. What applies on a condition, or while an item is held, is in
  `statistic_bonuses.not_counted`: mention it where it matters. `ac` is always
  the AC with no shield raised; quote `shield.ac_raised` beside it when the
  character carries one.
- Its `strikes` gives the attack modifier and damage with each weapon recorded
  and each unarmed attack the character has, and says what they are made of. What applies only at times (Rage, Sneak
  Attack) is in `strikes.not_counted`; quote it with them. Don't record a fist,
  claw or stance attack as a weapon: it is worked out. Record what it depends on:
  the attack picked in a feat as that choice's `parameter` (`claw`), an animal
  instinct's animal as an `other` choice with the pick `animal-instinct` and the
  `parameter` `bear`, and handwraps of mighty blows as an item with its `runes`
  and `invested`.
- Untrained Improvisation (also from Clever Improviser) and Eclectic Skill are
  in its `skills`; `untrained_proficiency` names the feat and its value, which
  an untrained Lore gets as well. Those skills still count as untrained: they
  meet no prerequisite, and Untrained Improvisation opens no trained action.
  Under Proficiency without Level such a feat is reported as not counted.
  `untrained_weapon_proficiency` is the same for attacks with weapons the
  character is untrained with (Martial Experience, Warrior's Training Ring).
- Its `bulk` counts an item as stowed only if the item's `container` names what
  it is in, so set that field for what goes in the backpack. Being encumbered
  is reported, not applied to AC or Speed.
- **Replaying a plan cannot derive everything.** The file states the skills
  below outright; it has nowhere to state a Hit Point bonus. Say
  so rather than letting a number stand unexplained:
  - A skill the player picks because a feat trains one -- Rogue Dedication's
    "Stealth or Thievery plus one skill of your choice". Record a
    `skillTraining` choice at the feat's level, with `grantedBy` the feat's
    slug; the sheet's Advancement page then names the skill on that level. A
    skill or Lore the feat names outright (Wizard Dedication's Arcana, Orc
    Lore's rising Lore) is applied without being recorded; if the character
    already had it, the replacement is one of the open picks below.
  - Hit Points the record doesn't settle (#61). Every feat, heritage, granted
    feat and worn item whose rules raise them is counted, Fighter Resiliency's
    3 for each archetype class feat included. What isn't counted, such as a
    bonus with a condition, is listed in `hp_bonuses.not_counted` of
    `build_calculate_derived_stats`: tell the user. A feat that gives one of the
    player's choice (General Training) counts only if the feat it gave is that
    choice's `parameter` (`toughness`).
  - A skill or Lore of the player's choice from a heritage, background, class
    feature, subclass option, feat, or an Intelligence boost after 1st level
    (`unlocks.intelligence_gain`, which gives a language too). The skills and Lores those name (Battle-Ready Orc's
    Intimidation, an apparition's two Lores, a Commander's Warfare Lore and its
    later ranks) are applied by themselves: don't record them, or spend an
    increase on them. But where the source says "of your choice" (Skilled
    Human), or trains a skill the character already has, the player picks
    another. `build_get_level_up_choices` lists those in
    `unlocks.open_skill_picks`, and `build_validate_build` warns while one is
    unspent. Ask, then record a `skillTraining` choice with `grantedBy` the slug
    given there. An older file may record a granted skill as a pick of its own;
    the same warnings say which to delete.
- **An apex item's attribute bonus is applied, once.** Mark the item `invested`
  (armor: `worn`) and its attribute goes up by 1, or to +4 if that is higher,
  in every number that uses it. Don't add it to the boosts. Only one apex item
  counts, the first one listed.
  - Set `apexAttribute` on the item where the player chooses the attribute: the
    Viridian Crown, the heroic artifacts, or an item given the apex trait for
    the day (Divine Apex). Without it no bonus is counted, and
    `build_validate_build` warns.
  - An item that raises Intelligence also gives a trained skill and a language
    for each +1. They are the player's choice, fixed the first time the item is
    invested, so ask. Record a `skillTraining` and a `language` choice at the
    level it was first invested, both with `grantedBy` the item's slug.
  - A Pathbuilder export or `build` already has the bonus in its attributes, and
    nothing is added to it.
- **An item that raises a skill someone chose needs that skill in its
  `parameter`**: an Essence Charm, an Entertainer's Cincture, an Orc Warmask, a
  heroic artifact. Without it the bonus isn't counted, and
  `build_calculate_derived_stats` asks for it in `not_counted`, with the options.
  A Helm of Zeal follows the deity and a Crown of Witchcraft the patron, so
  leave it out there. Other items with a choice (a Charm of Resistance's damage
  type) can record it the same way; the inventory prints it.
- **An Armored Skirt or Plated Duster changes the armor under it** (AC, Dex cap,
  Strength, and its category, so the proficiency rank too) as soon as it is
  carried loose. Put it in a `container` when it isn't worn.
- **Gear, spells and coins are recorded as they are now**, in the top-level
  `gear` and `spellcasting`. Without more, a sheet or export at another level has
  that level's feats and proficiencies but today's equipment, so its AC and
  attacks are not what they were or will be, and an apex item raises its
  attribute there too. An entry of the plan can have a `gear` and a
  `spellcasting` of its own, which hold from that level until the next one that
  has them: what the character had then, or is going to have. It is optional, so
  ask before keeping it up. On a level up, `{"op": "keep_state"}` as the first
  edit of `build_edit_character` records the level being left.
- **An elementalist's philosophy** is an `other` choice at level 1 that picks
  `elemental-magic`, with `elemental-cycle` or `inner-sea-elementalism` as its
  `parameter`. It decides which spells are on their list.
- **`other` in the plan is for a feat that spends no slot**, such as one the GM
  awards or the multiclass dedication an Eldritch Trickster starts with: it is
  gained with all it grants. Don't record a feat there that a class feature,
  heritage or background gives by itself.
- **A feat of the player's choice that something gives** goes there too, with
  `grantedBy` the giver's slug: a Versatile Human's general feat
  (`versatile-human`), an Ancient Elf's dedication, a Fury Instinct's barbarian
  feat, the impulse feat of each Gate's Threshold, Corpse Stitcher's Risky
  Surgery or Stitch Flesh. A feat that gives another (Natural Ambition, General
  Training) can name it as its own `parameter` instead.
  `build_get_level_up_choices` lists what a level leaves open in
  `unlocks.open_feat_picks`, and `build_validate_build` warns while one is
  missing, isn't what the giver allows, or lacks its prerequisites. Ask the
  player. Listing the feat under `automatic` doesn't give it.
- **A background's choice of skill** is a `skillTraining` choice at level 1 with
  `grantedBy` the background's slug. The feat that goes with the skill (Money
  Counter's Eye for Numbers with Society) comes by itself: don't record it.
- **An option inside a heritage or background** that is neither a skill nor a
  feat is an `other` choice at level 1 that picks the heritage or background,
  with the option as `parameter`: `warden-human-bb` with `hp`, `fortitude` or
  `armor`, `willowshore-urchin` with `bitter`.
- **A `spell` choice in the plan only says when a spell was learned.** What the
  character casts is what `spellcasting.entries` lists, so record it there.
- **A wizard, magus or witch prepares from fewer spells than their list has.**
  An entry's `spells` is what is prepared; everything in the spellbook, or known
  to the witch's familiar, goes in its `spellbook`, each spell at its own rank.
  Have the player pick both: a wizard's book starts with 10 cantrips and five
  1st-rank spells, a magus's with 8 and five, a witch's familiar with 10, five
  and the patron's spell. Each level adds two of any rank they have slots for.
  A wizard's school adds two 1st-rank spells of its curriculum, and one of each
  new rank. `build_validate_character` warns of a prepared spell that isn't in
  the book, and of one that is on another list and that nothing gives.
- **Focus spells come from what the character has.** `focus_spells` in
  `build_list_available_spells` lists those that the recorded options give or
  offer. `mechanics` in `rules_get_entry` of the deity has its domains and their
  spells, for Domain Initiate or Deity's Domain. `build_validate_build` warns of
  one that nothing recorded gives. **A monk's qi spells are divine or occult**:
  ask which, and list them in an entry of type `focus` with that `tradition`,
  else divine is assumed.
- **Proficiency with some weapons only** (a cleric's deity's favored weapon, a
  gunslinger's firearms, an ancestry's familiarity feat) is applied by itself,
  and `weapon_ranks` in `build_calculate_derived_stats` shows it. Where the
  player picks the weapon or group, record that: the feat's `parameter`, or for
  a class feature an `other` choice such as `fighter-weapon-mastery` with the
  `parameter` `sword`. Weapon Proficiency needs one (`dwarven-war-axe`) only
  where the character has all martial weapons already, from their class or from
  taking it before.
- **A save or Perception rank the player chooses** counts only once the choice
  is recorded. For a monk's Path to Perfection (7th, master), Second Path
  (11th, a different save, master) and Third Path (15th, one of those two,
  legendary), add an `other` choice at that level: `path-to-perfection`,
  `second-path-to-perfection` or `third-path-to-perfection` with the save
  (`fortitude`) as its `parameter`. For Canny Acumen and Perfection's Path it is
  the feat's own `parameter`. `build_get_level_up_choices` lists what a level
  leaves open in `unlocks.open_rank_picks`, weapon groups included, and
  `build_validate_build` warns while a save is unrecorded or not allowed. Ask
  the player; don't write a `proficiencyOverrides` entry instead. A Pathbuilder
  export doesn't say what was chosen: `_import.open_rank_picks` has what its
  ranks leave open.
- **Armor from feats** (Armor Proficiency, Sentinel Dedication and the like) is
  applied by itself, in the order the feats were taken: which kinds of armor
  each one trains follows from what the character has by then. Record nothing
  but the feat; a `proficiencyOverrides` entry for it is no longer needed.
- **Natural armor** is in the AC by itself: a hide, shell or chassis that is
  armor (Titan Nagaji, Hardshell Surki, Tough Skin, Reinforced Chassis), and
  scales that give a bonus while unarmored (Scaly Hide). Add nothing to the gear
  for it until runes are etched on it; then list the item that `runes_note` in
  the result's `armor` names, `worn`, with those `runes`. A character with the
  first kind can't wear other armor: don't offer or buy any, and pass on what
  `conflicts` in `armor` says. Runes on Wormskin's flesh have no item of their
  own: record them on worn `explorers-clothing`.
- `build_validate_build` checks skill ranks against the levels that allow them
  (expert from the first skill increase, 2nd level for a Rogue or Investigator;
  master from 7th, legendary from 15th), and warns if a save/Perception/weapon/
  armor/class-DC or spellcasting proficiency rank is lower than the character
  should have by their level.
- It also holds skill increases against those the character gets. In a
  character document that is done level by level: spent where the class gives
  none, too many, a rank too early, still unspent, or hidden by a
  `proficiencyOverrides` entry. An increase that a feat gave needs the feat's
  slug as its `grantedBy`, or it counts as the class's. A Pathbuilder build has
  no such history, so only the total is compared, and where something in it is
  not known the result says so in `not_checked`: tell the user, rather than
  calling the skills checked.
- `build_list_available_feats` with `feat_category="archetype"` finds any
  eligible archetype/dedication feat; add `archetype="Medic"` to browse only
  that archetype's feats, its Additional Feats included. Until the dedication
  is taken that is usually just the dedication, since the character has to
  qualify.
- `build_list_available_spells` resolves max rank and actual per-rank spell
  slot counts from the class's real level-by-level table (`spell_slots`),
  correct for Magus/Summoner's genuinely different (delayed, non-monotonic)
  progression too, and from archetype spellcasting feats
  (`archetype_spell_slots`) -- no need to pass `max_rank` for either. Pass it
  explicitly for a caster class's second tradition from an archetype, which
  otherwise gets the class's cap, and pass `max_rank=1` for a non-caster with
  only a dedication, which gives cantrips but no slots.
- **A class archetype** (Battle Harbinger, Flexible Spellcaster, Wellspring
  Mage, Warrior of Legend, War Mage and so on) is chosen at 1st level, takes
  its dedication as the 2nd-level class feat, and excludes every other one.
  Record its class feature in `build.subclasses`, under the choice it settles
  (`cleric-doctrine: battle-creed`), or under `class-archetype` if it settles
  none (`flexible-spell-preparation`), so that it already counts at 1st level
  while the plan has no dedication yet. With either one recorded, every tool
  applies what it does to spell slots, cantrips, class features and ranks. What
  no tool applies is in the warnings of `build_validate_build` and in
  `_derivation.class_archetype_notes`: pass that on to the user.
- `build_retrain_choice` swaps feats, skill increases and trained skills, one
  at a time. It doesn't handle a class feature (an order, a bloodline), a spell
  in a repertoire, or a rebuild. For a class feature, ask what the GM allows,
  change it in `build.subclasses`, say what it was and why in `notes[]`, and
  re-run both validators. (One recorded as a `subclass` choice in the plan is
  marked `status: retrained`, its old pick in `alternatives`.) Check `dependsOn`
  first: another choice may exist only to serve the one being removed.
- Of the 8 character-building variant rules `rules_list_variant_rules`
  surfaces, **Automatic Bonus Progression**, **Mythic Characters** and
  **Level 0 Characters** don't change any tool's computed output -- if the
  user is using one of those, track its effects by hand and say so rather than
  letting a tool result imply it's already accounted for. Under Proficiency
  without Level, a DC printed in an item's or creature's text isn't adjusted:
  subtract that item's or creature's level.
- PFS legality (`pfs_legal_only` / the `pfs` field on feat/rules results) is
  a rarity-based heuristic plus a hand-curated override file, **not**
  authoritative -- there's no structured feed for Paizo's actual Character
  Options page in the data this project ingests. Always say so when it comes
  up, and check anything that actually matters to their table with
  `rules_search_aon`, whose `pfs` value is the rating Archives of Nethys
  records for that printing.
- Animal companion types aren't in the ingested data, only the feats that
  grant and improve a companion. When a build gains one, list the types with
  `rules_search_aon(type="Animal Companion", limit=200, max_chars=0)` and read
  the chosen one with `rules_search_aon("Wolf", type="Animal Companion")`,
  skipping any result whose `replaced_by` names a Remaster printing. No tool
  computes a companion's statistics, so work them out from those entries and
  say so.

- Character files are gitignored and nothing else holds a copy. There is no
  history to recover a broken one from, so validate after writing rather than
  before, and don't overwrite a file you have not read.

If the user runs into one of these, say what's not covered rather than
guessing at an answer the tools can't yet back up.
