"""queue_room.py - a running queue match (not a tournament game) as one player, or a website admin, may see it.

The bot saves the match's state to aoe_matches.active_state at every step. This turns it into what the Queue page
shows: the team-size choice (uneven queues), the captain coin flip and pick order, the player draft, confirming or
swapping teams, and - through main._room_view, the same code as the tournament match room - the map veto, civ bans,
civ picks, start and result. Hidden things stay hidden exactly as in Discord: the opponent's bans until both sides
have locked in, and the opponent's civs until both teams have locked in.
"""
from typing import Optional

ROOM_PHASES = ("map_veto_coinflip", "map_veto", "civ_ban", "civ_select", "pre_match", "in_match")
DRAFT_PHASES = ("team_size_pick", "coin_flip", "draft", "teams_confirm")

# What the website may ask the bot to do for a queue match
QUEUE_ACTIONS = {
    "team_size", "draft_flip", "first_pick", "draft_pick", "change_captain", "teams_confirm", "swap",   # before the civs
    "veto_flip", "veto_order", "veto_ban", "skip_map_ban",                                              # 1v1 map
    "civ_ban", "skip_bans", "civ_pick", "civ_lock", "start", "victory", "cancel",                        # civs and the game
}
PLAYER_KEYS = ("player", "a", "b")          # actions that name a player send their public ID; the server swaps in the Discord ID


def uneven_sizes(queue_type: str):
    """'4v3' -> (4, 3); None for even queues."""
    try:
        a, b = (int(x) for x in str(queue_type).lower().split("v"))
    except ValueError:
        return None
    return (max(a, b), min(a, b)) if a != b else None


def current_picker(state: dict) -> Optional[str]:
    """The captain whose turn it is in the draft (the same rule as MatchState.current_picker in the bot)."""
    order, step = state.get("pick_order") or [], int(state.get("pick_step") or 0)
    if step >= len(order):
        return None
    idx = order[step]
    if not state.get("is_uneven") and state.get("first_pick_team") == 2:
        idx = 1 - idx
    return str(state.get("captain1_id") if idx == 0 else state.get("captain2_id"))


def upcoming_picks(state: dict) -> list:
    """Which team picks at each remaining step of the draft: [1, 2, 2, 1, ...]."""
    order, step = state.get("pick_order") or [], int(state.get("pick_step") or 0)
    flip = not state.get("is_uneven") and state.get("first_pick_team") == 2
    return [(1 - i if flip else i) + 1 for i in order[step:]]


def queue_room_view(state: dict, uid: str, names: dict, admin: bool, room_view, pub, thread_url: Optional[str]) -> Optional[dict]:
    if not state or state.get("is_tournament") or state.get("series_rules"):
        return None
    ids = [str(x) for x in state.get("all_player_ids") or []]
    playing = uid in ids
    if not playing and not admin:
        return None
    nm = lambda i: (names.get(str(i)) or {}).get("username") or "A player"
    t1 = [str(x) for x in state.get("team1_ids") or []]
    t2 = [str(x) for x in state.get("team2_ids") or []]
    pool = [str(x) for x in state.get("remaining_ids") or []]
    cap = {1: str(state.get("captain1_id")), 2: str(state.get("captain2_id"))}
    elo = {str(k): v for k, v in (state.get("elo_tags") or {}).items()}
    phase = state.get("phase") or ""
    my_team = 1 if uid in t1 else 2 if uid in t2 else None
    my_cap = 1 if uid == cap[1] else 2 if uid == cap[2] else None
    one = state.get("queue_type") == "1v1"

    def person(i):
        return {"id": pub(i), "name": nm(i), "me": i == uid, "captain": i in (cap[1], cap[2]), "elo": elo.get(i)}

    pa = state.get("pending_action")
    pending = None
    if pa in ("victory", "cancel", "skip_bans", "skip_map"):
        by = str(state.get("pending_by_id") or "")
        pending = {"action": pa, "by": nm(by), "by_me": by == uid, "my_side": state.get("pending_team") == my_team and my_team is not None,
                   "winner_team": state.get("pending_winner") if pa == "victory" else None}

    out = {
        "match_id": state.get("match_id"), "queue_type": state.get("queue_type"), "one_v_one": one, "phase": phase,
        "thread_url": thread_url, "playing": playing, "spectator": not playing, "admin": admin and not playing,
        "my_team": my_team, "my_captain_team": my_cap,
        "teams": [{"team": k, "mine": my_team == k, "captain": nm(cap[k]), "players": [person(i) for i in ids_]}
                  for k, ids_ in ((1, t1), (2, t2))],
        "pool": [person(i) for i in pool],
        "pending": pending,
        "can_cancel": bool(my_cap or (admin and not playing)) and phase != "",
        "stage": "wait",
    }
    can_act = bool(my_cap) or (admin and not playing)          # captains, or a website admin who isn't playing

    if phase in DRAFT_PHASES:
        sizes = uneven_sizes(state.get("queue_type"))
        fw = str(state.get("draft_flip_winner")) if state.get("draft_flip_winner") else None
        if phase == "team_size_pick" and not state.get("sizes_locked"):
            out.update(stage="team_size", sizes={"big": sizes[0], "small": sizes[1]} if sizes else None, can_act=can_act)
        elif phase in ("coin_flip", "team_size_pick") and not state.get("first_pick_team"):
            if not fw:
                out.update(stage="flip", flipper=nm(cap[1]), flipper_me=uid == cap[1], can_act=uid == cap[1] or (admin and not playing))
            else:
                out.update(stage="first_pick", winner=nm(fw), winner_me=fw == uid, can_act=fw == uid or (admin and not playing))
        elif phase == "draft":
            picker = current_picker(state)
            picker_team = 1 if picker == cap[1] else 2 if picker == cap[2] else None
            out.update(stage="draft", picker=nm(picker) if picker else None, picker_me=picker == uid, picker_team=picker_team,
                       upcoming=upcoming_picks(state)[:len(pool)], can_act=picker == uid or (admin and not playing))
        elif phase == "teams_confirm":
            out.update(stage="confirm", can_act=can_act)
        # Replacing a captain: before the coin flip, or after the pick order but before the first pick (as in Discord)
        open_change = (out["stage"] == "flip") or (out["stage"] == "draft" and not state.get("draft_started"))
        if open_change:
            teams = [k for k in (1, 2) if my_cap == k or (admin and not playing)]
            out["captain_change"] = {str(k): [person(i) for i in ((t1 if k == 1 else t2) + pool) if i != cap[k]] for k in teams}
        return out

    if phase in ROOM_PHASES:
        out["stage"] = "room"
        out["room"] = room_view(state, uid, names, admin and not playing)
        out["can_skip_map"] = one and phase in ("map_veto_coinflip", "map_veto") and not state.get("final_map")
        out["can_result"] = phase == "in_match" and can_act
    return out
