import logging
import os
import random
import re
import threading
import time
import unicodedata
import uuid
from dotenv import load_dotenv
from flask import Flask, request, abort

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    PushMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

CHANNEL_ACCESS_TOKEN = (os.getenv("LINE_CHANNEL_ACCESS_TOKEN") or "").strip()
CHANNEL_SECRET = (os.getenv("LINE_CHANNEL_SECRET") or "").strip()

REQUIRED_PLAYERS = 12
ROLE_COUNTS = {
    "마피아": 3,
    "경찰": 2,
    "의사": 1,
    "시민": 6,
}

INTRO_DURATION_SEC = 60     # 게임 시작 직후 동료 확인 및 연락 시간 1분
DAY_DURATION_SEC = 300      # 낮 5분
VOTE_DURATION_SEC = 60      # 투표시간 1분
NIGHT_DURATION_SEC = 120    # 밤 2분
WARNING_LEAD_SEC = 10       # 종료 10초 전 예고
COMMS_ALLOWED_PHASES = {"INTRO", "NIGHT"}

app = Flask(__name__)
configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)

if CHANNEL_SECRET:
    handler = WebhookHandler(CHANNEL_SECRET)
else:
    handler = None
    logger.warning("LINE_CHANNEL_SECRET is empty. Set it in Render Environment Variables.")

game_lock = threading.Lock()
# group_id -> game_state dict
games: dict[str, dict] = {}
# user_id -> 현재 참여 중인 group_id (1:1 밤 행동 및 동료 중계 매핑용)
user_active_game: dict[str, str] = {}


def reply_text(reply_token: str, text: str) -> None:
    if not CHANNEL_ACCESS_TOKEN:
        logger.warning("LINE_CHANNEL_ACCESS_TOKEN is missing; cannot send reply.")
        return
    try:
        with ApiClient(configuration) as api_client:
            MessagingApi(api_client).reply_message(
                ReplyMessageRequest(reply_token=reply_token, messages=[TextMessage(text=text)])
            )
    except Exception as e:
        logger.error(
            "Failed to reply message | type=%s status=%s body=%s err=%s",
            type(e).__name__,
            getattr(e, "status", None),
            getattr(e, "body", None),
            e,
        )


def push_text(to_id: str, text: str) -> bool:
    if not CHANNEL_ACCESS_TOKEN:
        logger.warning("LINE_CHANNEL_ACCESS_TOKEN is missing; cannot push message.")
        return False
    try:
        with ApiClient(configuration) as api_client:
            MessagingApi(api_client).push_message(
                PushMessageRequest(to=to_id, messages=[TextMessage(text=text)])
            )
        return True
    except Exception as e:
        logger.error(
            "Failed to push message to %s | type=%s status=%s body=%s err=%s",
            to_id,
            type(e).__name__,
            getattr(e, "status", None),
            getattr(e, "body", None),
            e,
        )
        return False


def get_group_member_name(group_id: str, user_id: str) -> str:
    if not CHANNEL_ACCESS_TOKEN:
        return user_id[-4:]
    try:
        with ApiClient(configuration) as api_client:
            profile = MessagingApi(api_client).get_group_member_profile(group_id, user_id)
            return profile.display_name or user_id[-4:]
    except Exception:
        return user_id[-4:]


def assign_roles(player_ids: list[str]) -> dict[str, str]:
    roles: list[str] = []
    for role_name, count in ROLE_COUNTS.items():
        roles.extend([role_name] * count)
    random.shuffle(roles)
    return dict(zip(player_ids, roles))


def format_player_list(game: dict) -> str:
    lines = []
    for uid in game["order"]:
        p = game["players"][uid]
        status = "🟢 생존" if p["alive"] else "💀 사망"
        lines.append(f"• {p['name']} ({status})")
    return "\n".join(lines)


def format_final_roles(game: dict) -> str:
    """게임 종료 시 모든 참가자의 실제 직업 및 최종 생사 공개"""
    lines = ["📋 [최종 직업 공개]"]
    for uid in game["order"]:
        p = game["players"][uid]
        role_label = p.get("role") or "미배정"
        status_label = "생존" if p["alive"] else "사망"
        lines.append(f"• {p['name']} — [{role_label}] ({status_label})")
    return "\n".join(lines)


def _normalize_alnum(text: str) -> str:
    """NFKC 정규화 후 한글/영문/숫자만 소문자로 추출"""
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(re.findall(r"[가-힣a-z0-9]+", normalized))


def _extract_leading_core_name(text: str) -> str:
    """닉네임 앞부분에 붙은 핵심 글자(한글/영문/숫자 연속 구간) 추출"""
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    m = re.match(r"^\s*([가-힣a-z0-9]+)", normalized)
    return m.group(1) if m else ""


def find_player_by_name(game: dict, name_query: str, prefer_alive: bool = False) -> str | None:
    """닉네임으로 플레이어 user_id 검색 (원문 일치 -> 공백/대소문자 무시 -> 핵심 이름/접두사/포함 순)"""
    cleaned = (name_query or "").strip()
    if not cleaned:
        return None

    candidates = list(game["players"].items())
    if prefer_alive:
        alive_only = [(uid, p) for uid, p in candidates if p["alive"]]
        if alive_only:
            candidates = alive_only

    # 1. 정확 일치
    for uid, p in candidates:
        if p["name"].strip() == cleaned:
            return uid

    # 2. 공백 및 대소문자 무시 일치
    norm_query = cleaned.replace(" ", "").lower()
    for uid, p in candidates:
        if p["name"].replace(" ", "").lower() == norm_query:
            return uid

    # 3. 이모지/위첨자/특수문자 제거 후 핵심 문자열 완전 일치
    core_query = _normalize_alnum(cleaned)
    if not core_query:
        return None

    for uid, p in candidates:
        if _normalize_alnum(p["name"]) == core_query:
            return uid

    # 4. 닉네임 앞부분 핵심 이름과 일치 (예: '유리🦭⁰⁹' -> '유리')
    for uid, p in candidates:
        if _extract_leading_core_name(p["name"]) == core_query:
            return uid

    # 5. 핵심 문자열이 포함된 닉네임 매칭 (가장 짧은 닉네임 우선)
    substring_matches: list[tuple[int, str]] = []
    for uid, p in candidates:
        core_name = _normalize_alnum(p["name"])
        if core_query in core_name:
            substring_matches.append((len(core_name), uid))

    if substring_matches:
        substring_matches.sort(key=lambda item: item[0])
        return substring_matches[0][1]

    return None


def relay_to_peers(game: dict, sender_uid: str, message_text: str) -> tuple[bool, str]:
    """시작 후 1분 연락 시간 또는 밤 시간에 생존한 같은 직업 동료에게 메시지 중계"""
    phase = game.get("phase")
    if phase not in COMMS_ALLOWED_PHASES:
        return False, "⚠️ 낮 토론 및 투표 시간에는 /무전을 사용할 수 없습니다. (시작 후 1분 연락 시간 및 밤 시간 전용)"

    sender = game["players"].get(sender_uid)
    if not sender or not sender["alive"]:
        return False, "⚠️ 생존한 참가자만 동료에게 메시지를 보낼 수 있습니다."

    role = sender["role"]
    if role not in ("마피아", "경찰"):
        return False, "⚠️ 동료 연락 중계는 마피아와 경찰만 사용할 수 있습니다."

    peers = [
        uid for uid, p in game["players"].items()
        if uid != sender_uid and p["alive"] and p["role"] == role
    ]
    if not peers:
        return False, f"⚠️ 현재 생존한 다른 {role} 동료가 없습니다."

    icon = "🤝" if role == "마피아" else "🕵️"
    relay_msg = f"{icon} [{role} 무전 - {sender['name']}]: {message_text}"
    delivered = 0
    for peer_uid in peers:
        if push_text(peer_uid, relay_msg):
            delivered += 1

    if delivered == 0:
        return False, "⚠️ 동료에게 메시지를 전달하지 못했습니다. 동료가 봇을 친구 추가했는지 확인해 주세요."
    return True, f"✅ {role} 동료 {delivered}명에게 메시지를 전달했습니다."


def check_winner(game: dict) -> str | None:
    alive_mafia = sum(1 for p in game["players"].values() if p["alive"] and p["role"] == "마피아")
    alive_citizen = sum(1 for p in game["players"].values() if p["alive"] and p["role"] != "마피아")
    if alive_mafia == 0:
        return "🎉 모든 마피아가 처형되었습니다! 시민 팀 승리!"
    if alive_mafia >= alive_citizen:
        return "🔫 마피아가 과반수를 차지했습니다! 마피아 팀 승리!"
    return None


def cancel_phase_timers(game: dict) -> None:
    for key in ("end_timer", "warn_timer"):
        t = game.get(key)
        if t is not None:
            t.cancel()
            game[key] = None


def schedule_phase_timers(
    group_id: str,
    game: dict,
    duration_sec: int,
    on_end_fn,
    warning_msg: str | None = None,
) -> None:
    cancel_phase_timers(game)
    phase_id = str(uuid.uuid4())
    game["phase_id"] = phase_id
    game["phase_started_at"] = time.monotonic()
    game["phase_duration_sec"] = duration_sec

    if warning_msg and duration_sec > WARNING_LEAD_SEC:
        def _on_warn():
            with game_lock:
                current = games.get(group_id)
                if not current or current.get("phase_id") != phase_id:
                    return
                push_text(group_id, warning_msg)

        wt = threading.Timer(duration_sec - WARNING_LEAD_SEC, _on_warn)
        wt.daemon = True
        game["warn_timer"] = wt
        wt.start()

    def _on_end():
        with game_lock:
            current = games.get(group_id)
            if not current or current.get("phase_id") != phase_id:
                return
            on_end_fn(group_id, current)

    et = threading.Timer(duration_sec, _on_end)
    et.daemon = True
    game["end_timer"] = et
    et.start()


def get_remaining_sec(game: dict) -> int:
    started = game.get("phase_started_at")
    duration = game.get("phase_duration_sec", 0)
    if started is None or duration <= 0:
        return 0
    return max(0, int(duration - (time.monotonic() - started)))


def cleanup_game(group_id: str, game: dict) -> None:
    cancel_phase_timers(game)
    for uid in game["players"]:
        if user_active_game.get(uid) == group_id:
            user_active_game.pop(uid, None)
    games.pop(group_id, None)


def finish_game_with_winner(group_id: str, game: dict, winner_msg: str, prefix_msg: str = "") -> None:
    parts = [p for p in (prefix_msg, winner_msg, format_final_roles(game)) if p]
    push_text(group_id, "\n\n".join(parts))
    cleanup_game(group_id, game)


def start_intro_phase(group_id: str, game: dict) -> None:
    """게임 시작 직후 1분 동안 마피아/경찰 동료 확인 및 연락/작전 상의 시간"""
    game["phase"] = "INTRO"
    push_text(
        group_id,
        f"⏱️ 게임 시작! 동료 확인 및 연락 시간입니다. (제한시간: 1분)\n"
        f"마피아와 경찰은 지금 1분간 1:1 채팅에서 `/무전 [메시지]`로 동료와 연락할 수 있습니다.\n"
        f"1분 뒤 자동으로 1일차 밤(2분)이 시작됩니다.\n\n{format_player_list(game)}",
    )
    schedule_phase_timers(
        group_id,
        game,
        INTRO_DURATION_SEC,
        start_night_phase,
        warning_msg="⏳ 동료 확인 및 연락 시간이 끝나기 10초 전입니다! 곧 1일차 밤이 시작됩니다.",
    )


def start_day_phase(group_id: str, game: dict, morning_msg: str = "") -> None:
    game["phase"] = "DAY"
    game["votes"] = {}
    body = (
        f"☀️ {game['day']}일차 낮이 되었습니다! (토론시간: 5분)\n"
        f"자유롭게 토론해 주세요. (낮 토론 중에는 `/무전` 사용 불가)\n"
        f"바로 투표하려면 `/투표진행`을 입력하세요.\n\n{format_player_list(game)}"
    )
    msg = f"{morning_msg}\n\n{body}" if morning_msg else body
    push_text(group_id, msg)
    schedule_phase_timers(
        group_id,
        game,
        DAY_DURATION_SEC,
        start_vote_phase,
        warning_msg="⏳ 낮이 끝나기 10초 전입니다! 곧 투표시간(1분)이 시작됩니다.",
    )


def start_vote_phase(group_id: str, game: dict) -> None:
    cancel_phase_timers(game)
    game["phase"] = "VOTE"
    game["votes"] = {}
    push_text(
        group_id,
        f"🗳️ 투표시간입니다! (제한시간: 1분)\n"
        f"`/투표 [닉네임]`으로 처형할 사람을 입력해 주세요.\n"
        f"미투표자 확인: `/투표현황` (한 명이 투표를 안 해도 1분 뒤 현재까지 표로 집계됩니다.)\n\n{format_player_list(game)}",
    )
    schedule_phase_timers(
        group_id,
        game,
        VOTE_DURATION_SEC,
        resolve_vote_phase,
        warning_msg="⏳ 투표시간이 끝나기 10초 전입니다! 투표를 마무리해 주세요.",
    )


def resolve_vote_phase(group_id: str, game: dict) -> None:
    if game.get("phase") != "VOTE":
        return
    cancel_phase_timers(game)
    alive_uids = {uid for uid, p in game["players"].items() if p["alive"]}
    votes = {uid: target for uid, target in game.get("votes", {}).items() if uid in alive_uids}

    if not votes:
        vote_result_msg = "⏰ 투표시간(1분)이 종료되었습니다. 투표가 없어 아무도 처형되지 않았습니다."
    else:
        counts: dict[str, int] = {}
        for t_uid in votes.values():
            counts[t_uid] = counts.get(t_uid, 0) + 1
        max_votes = max(counts.values())
        top = [u for u, c in counts.items() if c == max_votes]

        if len(top) > 1:
            vote_result_msg = "⚖️ 동표가 발생하여 아무도 처형되지 않았습니다."
        else:
            exec_uid = top[0]
            game["players"][exec_uid]["alive"] = False
            vote_result_msg = (
                f"⚖️ 투표 결과 [{game['players'][exec_uid]['name']}]님이 처형되었습니다. 💀\n"
                f"🔇 사망한 플레이어는 말할 수 없습니다."
            )

    winner = check_winner(game)
    if winner:
        finish_game_with_winner(group_id, game, winner, prefix_msg=vote_result_msg)
        return

    push_text(group_id, vote_result_msg)
    game["day"] += 1
    start_night_phase(group_id, game)


def start_night_phase(group_id: str, game: dict) -> None:
    game["phase"] = "NIGHT"
    game["night_actions"] = {
        "kill": None,
        "heal": None,
        "investigate_target": None,  # 경찰 팀 공용 조사 대상 1명(user_id)
    }
    game["acted_roles"] = set()
    game["acted_users"] = set()

    player_list_str = format_player_list(game)
    push_text(
        group_id,
        f"🌙 {game['day']}일차 밤이 되었습니다. (제한시간: 2분)\n"
        f"🔇 밤에는 채팅창에서 말할 수 없습니다!\n"
        f"마피아(/킬), 경찰(/조사), 의사(/치료)는 봇과의 1:1 채팅에서 닉네임을 입력해 주세요.\n\n{player_list_str}",
    )

    for uid, p in game["players"].items():
        if not p["alive"]:
            continue
        role = p["role"]
        if role == "마피아":
            push_text(
                uid,
                f"🔫 [마피아 전용] 처치할 대상의 닉네임을 입력하세요. (2분)\n"
                f"예) /킬 홍길동 (하루 1명 습격, 마지막 입력 대상 적용)\n"
                f"동료 연락: /무전 [할 말]\n\n{player_list_str}",
            )
        elif role == "경찰":
            push_text(
                uid,
                f"🔍 [경찰 전용] 조사할 대상의 닉네임을 입력하세요. (2분)\n"
                f"예) /조사 김철수 (하룻밤 총 1명 조사, 마지막 입력 대상 적용)\n"
                f"동료 연락: /무전 [할 말]\n\n{player_list_str}",
            )
        elif role == "의사":
            push_text(
                uid,
                f"💉 [의사 전용] 치료할 대상의 닉네임을 입력하세요. (2분)\n"
                f"예) /치료 이영희\n\n{player_list_str}",
            )

    schedule_phase_timers(
        group_id,
        game,
        NIGHT_DURATION_SEC,
        resolve_night_phase,
        warning_msg="⏳ 밤이 끝나기 10초 전입니다! 밤 행동을 마무리해 주세요.",
    )


def resolve_night_phase(group_id: str, game: dict) -> None:
    if game.get("phase") != "NIGHT":
        return
    cancel_phase_timers(game)
    kill_uid = game["night_actions"]["kill"]
    heal_uid = game["night_actions"]["heal"]
    inv_target_uid = game["night_actions"]["investigate_target"]

    # 경찰 조사 결과 전송 (하룻밤 총 1명 조사 결과를 생존한 경찰에게 전달)
    if inv_target_uid and inv_target_uid in game["players"]:
        target_name = game["players"][inv_target_uid]["name"]
        is_mafia = game["players"][inv_target_uid]["role"] == "마피아"
        res = "마피아가 맞습니다! 🔫" if is_mafia else "마피아가 아닙니다. 👤"
        for police_uid, p in game["players"].items():
            if p["alive"] and p["role"] == "경찰":
                push_text(police_uid, f"🔍 조사 결과: [{target_name}]님은 {res}")

    # 밤 사망 및 치료 판정
    if kill_uid and kill_uid == heal_uid:
        saved_name = game["players"][kill_uid]["name"]
        morning_msg = (
            f"☀️ {game['day']}일차 아침이 밝았습니다.\n"
            f"어젯밤 [{saved_name}]님이 마피아에게 습격당했지만, 의사의 치료를 받고 살아났습니다! 💉✨"
        )
    elif kill_uid:
        game["players"][kill_uid]["alive"] = False
        morning_msg = (
            f"☀️ {game['day']}일차 아침이 밝았습니다.\n"
            f"어젯밤 [{game['players'][kill_uid]['name']}]님이 마피아에게 습격당해 사망했습니다. 💀\n"
            f"🔇 사망한 플레이어는 말할 수 없습니다."
        )
    else:
        morning_msg = (
            f"☀️ {game['day']}일차 아침이 밝았습니다.\n"
            f"어젯밤은 아무도 사망하지 않았습니다! ✨"
        )

    winner = check_winner(game)
    if winner:
        finish_game_with_winner(group_id, game, winner, prefix_msg=morning_msg)
        return

    start_day_phase(group_id, game, morning_msg=morning_msg)


@app.route("/", methods=["GET"])
def health():
    return "ABYSS 12P Mafia Bot is running.", 200


@app.route("/callback", methods=["POST"])
def callback():
    if handler is None:
        logger.error("Webhook received but LINE_CHANNEL_SECRET is not configured.")
        abort(500)
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK", 200


def handle_message(event):
    source = event.source
    user_id = getattr(source, "user_id", None)
    group_id = getattr(source, "group_id", None)
    text = (event.message.text or "").strip()
    if not text or not user_id:
        return

    # 1. 그룹 채팅방 명령어
    if group_id:
        if not text.startswith("/"):
            return
        parts = text.split(maxsplit=1)
        cmd = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        with game_lock:
            game = games.get(group_id)

            if cmd == "/마피아생성":
                if game:
                    reply_text(event.reply_token, "⚠️ 이미 진행 중이거나 모집 중인 게임이 있습니다.")
                    return
                games[group_id] = {
                    "phase": "RECRUITING",
                    "phase_id": None,
                    "phase_started_at": None,
                    "phase_duration_sec": 0,
                    "end_timer": None,
                    "warn_timer": None,
                    "day": 1,
                    "order": [],
                    "players": {},
                    "votes": {},
                    "night_actions": {},
                    "acted_roles": set(),
                    "acted_users": set(),
                }
                reply_text(
                    event.reply_token,
                    f"🎭 마피아 게임 모집을 시작합니다! (정원 {REQUIRED_PLAYERS}명: 마피아 3 · 경찰 2 · 의사 1 · 시민 6)\n"
                    f"참가하려면 `/참가`를 입력하세요.",
                )
                return

            if cmd == "/참가":
                if not game or game["phase"] != "RECRUITING":
                    reply_text(event.reply_token, "⚠️ 현재 참가 모집 중인 게임이 없습니다. `/마피아생성`을 먼저 입력해 주세요.")
                    return
                if user_id in game["players"]:
                    reply_text(event.reply_token, "이미 참가하셨습니다.")
                    return
                if len(game["order"]) >= REQUIRED_PLAYERS:
                    reply_text(event.reply_token, f"⚠️ 이미 정원({REQUIRED_PLAYERS}명)이 찼습니다. `/게임시작`으로 시작해 주세요.")
                    return

                name = get_group_member_name(group_id, user_id)
                game["order"].append(user_id)
                game["players"][user_id] = {"name": name, "role": None, "alive": True}
                user_active_game[user_id] = group_id
                reply_text(
                    event.reply_token,
                    f"✅ [{name}]님 참가 완료! ({len(game['order'])}/{REQUIRED_PLAYERS}명)",
                )
                return

            if cmd == "/게임시작":
                if not game or game["phase"] != "RECRUITING":
                    return
                if len(game["order"]) != REQUIRED_PLAYERS:
                    reply_text(
                        event.reply_token,
                        f"⚠️ {REQUIRED_PLAYERS}명이 모여야 시작할 수 있습니다. (현재 {len(game['order'])}/{REQUIRED_PLAYERS}명)",
                    )
                    return

                roles = assign_roles(game["order"])
                for uid, role in roles.items():
                    game["players"][uid]["role"] = role

                mafia_names = [
                    game["players"][uid]["name"]
                    for uid, r in roles.items()
                    if r == "마피아"
                ]
                police_names = [
                    game["players"][uid]["name"]
                    for uid, r in roles.items()
                    if r == "경찰"
                ]

                for uid, role in roles.items():
                    my_name = game["players"][uid]["name"]
                    if role == "마피아":
                        peers = [n for n in mafia_names if n != my_name]
                        peer_str = ", ".join(peers) if peers else "없음(단독)"
                        msg = (
                            f"🎭 당신의 직업은 [마피아]입니다.\n"
                            f"🤝 마피아 동료: {peer_str}\n"
                            f"지금부터 1분 동안 `/무전 [메시지]`로 동료와 연락할 수 있습니다."
                        )
                    elif role == "경찰":
                        peers = [n for n in police_names if n != my_name]
                        peer_str = ", ".join(peers) if peers else "없음(단독)"
                        msg = (
                            f"🎭 당신의 직업은 [경찰]입니다.\n"
                            f"🕵️ 경찰 동료: {peer_str}\n"
                            f"지금부터 1분 동안 `/무전 [메시지]`로 동료와 연락할 수 있습니다."
                        )
                    else:
                        msg = f"🎭 당신의 직업은 [{role}]입니다."

                    ok = push_text(uid, msg)
                    if not ok:
                        reply_text(
                            event.reply_token,
                            f"⚠️ [{my_name}]님이 봇을 친구 추가하지 않아 DM을 보낼 수 없습니다.",
                        )
                        return

                reply_text(
                    event.reply_token,
                    "🎭 12명 직업 배정(마피아 3 · 경찰 2 · 의사 1 · 시민 6)이 완료되었습니다! 1:1 채팅을 확인해 주세요.",
                )
                start_intro_phase(group_id, game)
                return

            if cmd == "/투표진행":
                if not game:
                    reply_text(event.reply_token, "⚠️ 진행 중인 게임이 없습니다.")
                    return
                if game["phase"] == "VOTE":
                    reply_text(event.reply_token, "⚠️ 이미 투표시간이 진행 중입니다.")
                    return
                if game["phase"] != "DAY":
                    reply_text(event.reply_token, "⚠️ 낮 시간에만 `/투표진행`으로 투표시간을 시작할 수 있습니다.")
                    return

                reply_text(event.reply_token, "🗳️ 토론을 마치고 투표시간(1분)으로 전환합니다.")
                start_vote_phase(group_id, game)
                return

            if cmd == "/투표현황":
                if not game or game["phase"] != "VOTE":
                    reply_text(event.reply_token, "⚠️ 지금은 투표시간이 아닙니다.")
                    return
                alive_uids = [uid for uid in game["order"] if game["players"][uid]["alive"]]
                votes = game.get("votes", {})
                unvoted_names = [game["players"][uid]["name"] for uid in alive_uids if uid not in votes]
                rem_sec = get_remaining_sec(game)
                unvoted_str = ", ".join(unvoted_names) if unvoted_names else "없음(전원 완료)"
                reply_text(
                    event.reply_token,
                    f"🗳️ 투표 현황 ({len(votes)}/{len(alive_uids)}명 완료 · 남은 시간 {rem_sec}초)\n"
                    f"⏳ 미투표자: {unvoted_str}",
                )
                return

            if cmd == "/투표":
                if not game or game["phase"] != "VOTE":
                    reply_text(event.reply_token, "⚠️ 지금은 투표시간이 아닙니다. 투표시간(1분)에 투표해 주세요.")
                    return
                if user_id not in game["players"] or not game["players"][user_id]["alive"]:
                    reply_text(event.reply_token, "⚠️ 생존한 참가자만 투표할 수 있습니다.")
                    return
                if not arg:
                    reply_text(event.reply_token, "⚠️ 투표할 대상의 닉네임을 입력해 주세요. 예) /투표 홍길동")
                    return

                target_uid = find_player_by_name(game, arg, prefer_alive=True)
                if not target_uid:
                    reply_text(event.reply_token, f"⚠️ '{arg}' 닉네임을 가진 생존 참가자를 찾을 수 없습니다.")
                    return
                if not game["players"][target_uid]["alive"]:
                    reply_text(event.reply_token, "⚠️ 이미 사망한 플레이어입니다.")
                    return

                game["votes"][user_id] = target_uid
                alive_count = sum(1 for p in game["players"].values() if p["alive"])
                reply_text(
                    event.reply_token,
                    f"🗳️ [{game['players'][user_id]['name']}]님이 [{game['players'][target_uid]['name']}]님에게 투표했습니다. ({len(game['votes'])}/{alive_count})",
                )

                if len(game["votes"]) >= alive_count:
                    resolve_vote_phase(group_id, game)
                return

            if cmd == "/게임종료":
                if game:
                    cleanup_game(group_id, game)
                    reply_text(event.reply_token, "🛑 마피아 게임을 강제 종료했습니다.")
                return

    # 2. 1:1 개인 채팅 명령어 (동료 무전 중계 및 직업별 밤 행동 전용)
    else:
        with game_lock:
            gid = user_active_game.get(user_id)
            game = games.get(gid) if gid else None
            if not game or game["phase"] == "RECRUITING":
                return

            if not text.startswith("/"):
                return
            parts = text.split(maxsplit=1)
            cmd = parts[0]
            arg = parts[1].strip() if len(parts) > 1 else ""

            if cmd == "/무전":
                if not arg:
                    reply_text(event.reply_token, "⚠️ 동료에게 보낼 메시지를 입력해 주세요. 예) /무전 오늘 밤 누구 노릴까?")
                    return
                _, status_msg = relay_to_peers(game, user_id, arg)
                reply_text(event.reply_token, status_msg)
                return

            if game["phase"] != "NIGHT":
                return

            player = game["players"].get(user_id)
            if not player or not player["alive"]:
                return

            role = player["role"]
            command_role_map = {
                "/킬": "마피아",
                "/치료": "의사",
                "/조사": "경찰",
            }
            if cmd not in command_role_map:
                return

            req_role = command_role_map[cmd]
            if role != req_role:
                reply_text(event.reply_token, f"⚠️ {cmd} 명령어는 {req_role} 전용입니다.")
                return

            if not arg:
                reply_text(event.reply_token, f"⚠️ 대상의 닉네임을 입력해 주세요. 예) {cmd} 홍길동")
                return

            target_uid = find_player_by_name(game, arg, prefer_alive=True)
            if not target_uid:
                reply_text(event.reply_token, f"⚠️ '{arg}' 닉네임을 가진 생존 참가자를 찾을 수 없습니다.")
                return
            if not game["players"][target_uid]["alive"]:
                reply_text(event.reply_token, "⚠️ 이미 사망한 플레이어입니다.")
                return

            if role == "마피아":
                game["night_actions"]["kill"] = target_uid
                game["acted_roles"].add("마피아")
                game["acted_users"].add(user_id)
            elif role == "의사":
                game["night_actions"]["heal"] = target_uid
                game["acted_roles"].add("의사")
                game["acted_users"].add(user_id)
            elif role == "경찰":
                game["night_actions"]["investigate_target"] = target_uid
                game["acted_roles"].add("경찰")
                game["acted_users"].add(user_id)

            reply_text(event.reply_token, f"✅ [{game['players'][target_uid]['name']}]님을 선택했습니다.")

            active_roles = {
                p["role"] for p in game["players"].values()
                if p["alive"] and p["role"] in ("마피아", "경찰", "의사")
            }
            if active_roles.issubset(game["acted_roles"]):
                resolve_night_phase(gid, game)


if handler is not None:
    handler.add(MessageEvent, message=TextMessageContent)(handle_message)


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
