"""Finite RPG/NPC judgments; existing module functions own every state mutation."""
import asyncio
import json
import re

from backend.engine.jev import ask, choice, noul, Decision, Uncertain
from backend.engine.narrative_voice import state_pronoun_grounding

RPG = "wb_core_rpg"
NPC = "wb_npc_system"
PLOT = "wb_plot_director"


def _options(records, describe):
    mapping = {f"option_{i}": record for i, record in enumerate(records)}
    options = {key: describe(record) for key, record in mapping.items()}
    options["none"] = "None of these applies."
    return mapping, options


def _facts(value, path="context"):
    """Stable source excerpts, never generated evidence or shortened strings."""
    facts = {}
    if isinstance(value, dict):
        for key, item in value.items():
            facts.update(_facts(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            facts.update(_facts(item, f"{path}[{i}]"))
    elif isinstance(value, str):
        for i, sentence in enumerate(re.split(r"(?<=[.!?])\s+|\n+", value)):
            if sentence.strip():
                facts[f"{path}:{i}"] = sentence.strip()
    elif value is not None:
        facts[path] = str(value)
    return facts


DIFFICULTIES = ("trivial", "easy", "moderate", "hard", "extreme", "impossible")
POSITIVE_XP_REASONS = ("success", "failure", "ingenuity", "extraordinary")
CUSTOM_XP_REASONS = ("minor", "moderate", "major", "exceptional")
PLOT_INJECT_MODES = ("withhold", "hook_only", "active")


def _pick_plot_injection(d):
    selected, probs, conf = d.choice_distribution("inject")
    if selected not in PLOT_INJECT_MODES:
        raise Uncertain(d.reason or "uncertain choice: inject")
    prof = d.profile()
    if prof["choice_conf"] <= 0 or conf >= prof["choice_conf"]:
        return selected
    if selected == "withhold":
        if probs.get("withhold", 0.0) < prof["plot_withhold_prob"]:
            raise Uncertain(d.reason or "uncertain choice: inject")
        return "withhold"
    non_withhold = probs.get("hook_only", 0.0) + probs.get("active", 0.0)
    if non_withhold < prof["plot_non_withhold"] or probs.get(selected, 0.0) < prof["plot_sel_prob"]:
        raise Uncertain(d.reason or "uncertain choice: inject")
    return selected


def _pick_npc_introduction(d, valid_keys):
    selected, probs, conf = d.choice_distribution("npc")
    if selected == "unsupported":
        raise Uncertain("unsupported introduction")
    if selected not in valid_keys:
        raise Uncertain(d.reason or "uncertain choice: npc")
    prof = d.profile()
    if prof["choice_conf"] <= 0 or conf >= prof["choice_conf"]:
        return selected
    if selected == "none":
        if probs.get("none", 0.0) < prof["npc_none_prob"]:
            raise Uncertain(d.reason or "uncertain choice: npc")
        return "none"
    candidate_mass = 1.0 - probs.get("none", 0.0) - probs.get("unsupported", 0.0)
    if candidate_mass < prof["npc_cand_mass"] or probs.get(selected, 0.0) < prof["npc_sel_prob"]:
        raise Uncertain(d.reason or "uncertain choice: npc")
    return selected


def _pick_feasibility(d, fail_max):
    selected, probs, conf = d.choice_distribution("feasibility")
    val = int(selected)
    prof = d.profile()
    if prof["choice_conf"] > 0 and conf < prof["choice_conf"]:
        same_side = sum(p for k, p in probs.items() if (int(k) <= fail_max) == (val <= fail_max))
        nearby = sum(p for k, p in probs.items() if abs(int(k) - val) <= 2)
        if same_side < prof["feas_same_side"] or nearby < prof["feas_nearby"] or probs.get(selected, 0.0) < prof["feas_prob"]:
            raise Uncertain(d.reason or "uncertain choice: feasibility")
    return val


def _pick_xp_amount(d):
    selected, probs, conf = d.choice_distribution("amount")
    if selected == "outside":
        raise Uncertain("XP requires existing judge")
    val = int(selected)
    prof = d.profile()
    if prof["choice_conf"] > 0 and conf < prof["choice_conf"]:
        if val == 0:
            if probs.get("0", 0.0) < prof["xp_zero_prob"]:
                raise Uncertain(d.reason or "uncertain choice: amount")
        else:
            positive_mass = sum(probs.get(str(n), 0.0) for n in range(1, 51))
            if positive_mass < prof["xp_pos_mass"] or probs.get(selected, 0.0) < prof["xp_sel_prob"]:
                raise Uncertain(d.reason or "uncertain choice: amount")
    return val


def _pick_xp_reason(d, *, zero_key="routine", positive_keys=POSITIVE_XP_REASONS):
    selected = d.pick_supported("reason", unsupported=("unsupported",))
    if selected == "unsupported":
        raise Uncertain("XP requires existing judge")
    _, probs, conf = d.choice_distribution("reason")
    prof = d.profile()
    if prof["choice_conf"] > 0 and conf < prof["choice_conf"]:
        if selected == zero_key and probs.get(zero_key, 0.0) < prof["xp_reason_zero_prob"]:
            raise Uncertain(d.reason or "uncertain choice: reason")
        if selected != zero_key and sum(probs.get(k, 0.0) for k in positive_keys) < prof["xp_reason_pos_mass"]:
            raise Uncertain(d.reason or "uncertain choice: reason")
    return selected


async def grounded_reason(sdk, state, facts, categories, module, step):
    mapping, options = _options(list(facts.items()), lambda fact: {"source": fact[0], "text": fact[1]})
    options.pop("none")
    options["unsupported"] = "No supplied fact directly supports a concrete reason."
    d = await ask(sdk, state, {
        "category": choice("Choose the reason for the selected decision, or unsupported if it cannot be represented.",
                           {**categories, "unsupported": "Cannot represent this reason."}),
        "evidence": choice("Which supplied fact directly supports the reason for the selected decision? Do not infer an unstated fact.", options),
    }, module, step)
    try:
        category, evidence = d.pick_supported("category"), d.pick_supported("evidence")
        if "unsupported" in (category, evidence):
            raise Uncertain("reason needs a generated explanation")
        source, fact = mapping[evidence]
        # Scalar evidence needs its field identity (e.g. power = 1), not just its value.
        label = re.sub(r":\d+$", "", source).removeprefix("context.").replace(".", " > ")
        text = f"{categories[category]} — established context: {label} = {fact}"
        await d.finish("accepted")
        return text, d
    except asyncio.CancelledError:
        await d.finish("cancelled")
        raise
    except Uncertain as exc:
        d.reason = str(exc)
        return None, d


async def assess_action(sdk, prompt, character, practice, fail_max, evidence):
    skills = character.get("skills", {})
    active = [n for n, s in skills.items() if s.get("type", "active") == "active"]
    curses = [n for n, s in skills.items() if s.get("type") == "curse"]
    passives = [n for n, s in skills.items() if s.get("type") == "passive"]
    active_map, active_options = _options(active, lambda n: {"name": n, **skills[n]})
    curse_map, curse_options = _options(curses, lambda n: {"name": n, **skills[n]})
    active_options["unsupported"] = "The applicable skill cannot be represented by this list."
    curse_options["unsupported"] = "The curse ruling cannot be represented by this list."
    questions = {
        "substantive": noul("Is the player action substantive, with a contested outcome or mechanical consequence? Contested social attempts count; ordinary dialogue and routine actions do not."),
        "feasibility": choice("Choose the exact integer feasibility under the supplied scale, world facts, difficulty and custom judging instructions.",
                              {str(n): f"Feasibility {n}/10 under the supplied task's rubric." for n in range(1, 11)}),
        "difficulty": choice("Choose the difficulty of this action under the supplied instructions.",
                             {s: s for s in DIFFICULTIES}),
    }
    if active:
        questions["skill"] = choice("Which single active skill is used in the assessed action?", active_options)
    if curses:
        questions["curse"] = choice("Which single curse is triggered? Choose unsupported if several triggered curses cannot be represented by one.", curse_options)
    if practice and active:
        questions["practice"] = choice("Which single active skill is most relevant for practice progression on the player's action?", active_options)
    for i, name in enumerate(passives):
        questions[f"passive_{i}"] = noul(f"Does the passive skill {name!r} apply to this action? Evaluate its recorded description and conditions.")
    state = {"task": prompt, "character": character}
    d = await ask(sdk, state, questions, RPG, "rpg:action")
    try:
        substantive = d.yes("substantive")
        practice_name = None
        if "practice" in questions:
            selected = d.pick("practice")
            if selected == "unsupported":
                raise Uncertain("unsupported practice decision")
            practice_name = active_map.get(selected)
        if not substantive:
            await d.finish("skipped")
            return ({}, practice_name), d
        feasibility = _pick_feasibility(d, fail_max)
        difficulty = d.pick_ordinal("difficulty", DIFFICULTIES, radius=1)
        selected_skill = d.pick("skill") if "skill" in questions else "none"
        selected_curse = d.pick("curse") if "curse" in questions else "none"
        if "unsupported" in (selected_skill, selected_curse):
            raise Uncertain("unsupported skill or curse")
        if difficulty == "impossible" and feasibility > 2:
            raise Uncertain("inconsistent impossible ruling")
        prof = d.profile()
        applied = [name for i, name in enumerate(passives)
                   if d.yes(f"passive_{i}", high=prof["passive_high"], low=prof["passive_low"])]
        assessment = {"feasibility": feasibility, "difficulty": difficulty,
                      "skill_used": active_map.get(selected_skill, ""),
                      "curse_triggered": curse_map.get(selected_curse, ""),
                      "passive_effects": "; ".join(f"{n}: {skills[n].get('description', n)}" for n in applied),
                      "failure_reason": ""}
        if feasibility <= fail_max:
            reason, reason_call = await grounded_reason(sdk,
                {**state, "selected_assessment": assessment}, _facts(evidence),
                {"world_rule": "Conflicts with an established world rule",
                 "story_fact": "Conflicts with established circumstances",
                 "capability": "Exceeds the character's relevant capabilities",
                 "condition": "Prevented by a current condition"}, RPG, "rpg:failure_reason")
            if reason is None:
                await d.finish("fallback", reason_call.reason)
                return None, reason_call
            assessment["failure_reason"] = reason
        await d.finish("accepted")
        return (assessment, practice_name), d
    except asyncio.CancelledError:
        await d.finish("cancelled")
        raise
    except Uncertain as exc:
        d.reason = str(exc)
        return None, d


async def judge_xp(sdk, prompt, *, custom_rules=False):
    if custom_rules:
        reasons = {
            "none": "Did not meet the scenario's XP criteria (routine or ineligible action)",
            "minor": "Met a low-tier scenario XP criterion",
            "moderate": "Met a standard scenario XP criterion",
            "major": "Met a high-tier scenario XP criterion",
            "exceptional": "Met a top-tier scenario XP criterion",
            "unsupported": "Needs a specific explanation outside these categories",
        }
        zero_key = "none"
        positive_keys = CUSTOM_XP_REASONS
        amount_inst = "Choose the exact whole-number XP award under the supplied XP judgment guidelines. Choose outside if the guidelines call for an amount outside 0–50 XP."
        reason_inst = "Which tier best matches why XP was earned or withheld under the supplied scenario XP rules?"
    else:
        reasons = {
            "success": "Meaningful success",
            "failure": "An instructive failure",
            "ingenuity": "Risk or ingenuity",
            "extraordinary": "An extraordinary feat",
            "routine": "Routine, repeated, or unengaged action",
            "unsupported": "Needs a specific explanation outside these categories",
        }
        zero_key = "routine"
        positive_keys = POSITIVE_XP_REASONS
        amount_inst = "Choose the exact whole-number XP award under the supplied default rules. Use outside if the appropriate amount is not in the list."
        reason_inst = "Why was XP earned or withheld in the resolved scene?"
    d = await ask(sdk, {"task": prompt}, {
        "amount": choice(amount_inst,
                         {**{str(n): f"Award {n} XP" for n in range(51)}, "outside": "Award outside 0–50 XP"}),
        "reason": choice(reason_inst, reasons),
    }, RPG, "rpg:xp")
    try:
        amount = _pick_xp_amount(d)
        reason = _pick_xp_reason(d, zero_key=zero_key, positive_keys=positive_keys)
        if (amount == 0) != (reason == zero_key):
            raise Uncertain("inconsistent XP amount and reason")
        await d.finish("accepted")
        return {"xp_awarded": amount, "reason": reasons[reason]}, d
    except Uncertain as exc:
        d.reason = str(exc)
        return None, d


async def screen(sdk, state, questions, module, step):
    d = await ask(sdk, state, {key: noul(q) for key, q in questions.items()}, module, step)
    skip = bool(d.answers) and all(d.no_work(key) for key in questions)
    if skip:
        await d.finish("skipped")
    else:
        try:
            if any(d.yes(key) for key in questions):
                await d.finish("accepted")
            else:
                d.reason = "not certain enough to skip generation"
        except Uncertain as exc:
            d.reason = str(exc)
    return skip, d


def npc_context(state, candidates, *, player_action):
    """The caller selects its phase's action; an empty Continue stays empty."""
    from backend.engine import world_shared as _world_shared
    loc = {k: v for k, v in state.items() if k.startswith("player_location")}
    loc_info = _world_shared.current_location_info(state)
    if loc_info:
        for k in ("node_name", "map_label", "region"):
            if loc_info.get(k):
                loc[k] = loc_info[k]
    ctx = {
        "recent_story": list(state.get("history", []))[-5:],
        "player_action": player_action,
        "narrative_voice": state_pronoun_grounding(state),
        "characters": candidates, "turn": state.get("turn", 0),
        "location": loc,
        "story_threads": state.get("module_data", {}).get(NPC, {}).get("story_threads", []),
        "plot_direction": state.get("module_data", {}).get("wb_plot_director", {}),
        "instructions": state.get("module_instructions", {}),
    }
    world_summary = _world_shared.world_summary_for_jev(state)
    if world_summary:
        ctx["world_context"] = world_summary
    return ctx


async def npc_ids(sdk, state, candidates, kind):
    if not candidates:
        return set(), Decision()
    instruction = ("Is this character physically present with the player NOW? A mention, memory or discussion alone is not presence."
                   if kind == "presence" else
                   "Does this off-screen character have a concrete story reason RIGHT NOW to travel toward the player, such as a goal, grudge, debt, errand or plot tie? Most characters should not.")
    questions = {f"npc_{i}": noul({"question": instruction, "character_id": npc["id"]})
                 for i, npc in enumerate(candidates)}
    action_key = "input_text" if kind == "presence" else "last_input_text"
    context = npc_context(state, candidates, player_action=state.get(action_key, ""))
    d = await ask(sdk, context, questions, NPC, f"npc:{kind}")
    try:
        selected = {npc["id"] for i, npc in enumerate(candidates) if d.yes(f"npc_{i}")}
        await d.finish("accepted")
        return selected, d
    except Uncertain as exc:
        d.reason = str(exc)
        return None, d


async def introduce(sdk, state, candidates, prompt):
    mapping, options = _options(candidates, lambda npc: npc)
    options["none"] = (
        "Do NOT introduce anyone this turn (takes precedence during intimate, "
        "romantic, erotic, emotional, heart-to-heart, or private conversations/moments, "
        "wilderness/isolated settings, active combat, or when existing characters suffice)."
    )
    options["unsupported"] = "The decision needs reasoning not represented by the eligible candidates."
    context = {**npc_context(state, candidates, player_action=state.get("input_text", "")),
               "task": prompt}
    instruction = (
        "Choose the single eligible character the scene naturally calls for now, or none. "
        "Choose none unless there is a clear, non-intrusive opening; never intrude on "
        "intimate, emotional, or private moments. Respect the supplied introduction rules."
    )
    d = await ask(sdk, context, {"npc": choice(instruction, options)}, NPC, "npc:introduction")
    try:
        selected = _pick_npc_introduction(d, set(mapping) | {"none"})
        if selected == "none":
            await d.finish("accepted")
            return {"introduce": False}, d
        npc = mapping[selected]
        reason, reason_call = await grounded_reason(sdk, {**context, "selected_character": npc},
            _facts({"character": npc, "recent_story": context["recent_story"]}),
            {"need": "The scene calls for this character's role",
             "location": "The character belongs at this location",
             "thread": "The character serves an active story thread"}, NPC, "npc:introduction_reason")
        if reason is None:
            await d.finish("fallback", reason_call.reason)
            return None, reason_call
        await d.finish("accepted")
        return {"introduce": True, "npc_id": npc["id"], "reason": reason}, d
    except asyncio.CancelledError:
        await d.finish("cancelled")
        raise
    except Uncertain as exc:
        d.reason = str(exc)
        return None, d


async def plot_injection(sdk, state, thread, last_assessment=None):
    """Judge whether and how the active plot thread should be injected into the
    Storyteller prompt for the current turn ('withhold' | 'hook_only' | 'active').
    Only receives last_assessment when it is fresh from the end of the previous
    turn; otherwise determines readiness directly from recent_story and player_action."""
    options = {
        "withhold": (
            "Withhold external plot advancement this turn (takes precedence over "
            "hook_only and active): the player is in or initiating an intimate, "
            "erotic, romantic, emotional, heart-to-heart, or private conversation/moment "
            "where pushing plot complications or external events would intrude — even "
            "if the moment involves a character from the plot thread or thread_engaged "
            "was true."
        ),
        "hook_only": (
            "Inject only the subtle hook/breadcrumb: the scene is NOT in an intimate, "
            "emotional, or private hold beat, and has room for a light background hook "
            "or atmosphere without bringing in the complication or adversary."
        ),
        "active": (
            "Inject the full thread (hook and challenge/complication): the scene is "
            "NOT in an intimate, emotional, or private hold beat, and is open for "
            "advancing the plot thread and its complication."
        ),
    }
    context = {
        "recent_story": list(state.get("history", []))[-5:],
        "player_action": state.get("input_text", ""),
        "narrative_voice": state_pronoun_grounding(state),
        "turn": state.get("turn", 0),
        "thread": {k: thread.get(k, "") for k in ("title", "mode", "hook", "challenge", "stakes")},
    }
    if last_assessment is not None:
        context["last_turn_assessment"] = last_assessment
        instruction = (
            "Given the recent story, the player's current action, and the background "
            "assessment from the end of the last turn, how should this plot thread be "
            "injected into the Storyteller prompt for this turn? Choose withhold unless "
            "there is a clear, non-intrusive fit."
        )
    else:
        instruction = (
            "The background assessment from the end of the last turn is not available yet; "
            "determine readiness directly for yourself from the recent story and the player's "
            "current action how this plot thread should be injected into the Storyteller prompt "
            "for this turn. Choose withhold unless there is a clear, non-intrusive fit."
        )
    d = await ask(sdk, context, {"inject": choice(instruction, options)}, PLOT, "plot:inject")
    try:
        selected = _pick_plot_injection(d)
        await d.finish("accepted")
        return selected
    except asyncio.CancelledError:
        await d.finish("cancelled")
        raise
    except Uncertain as exc:
        d.reason = str(exc)
        await d.finish("fallback", d.reason)
        return None
