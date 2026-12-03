import os
import json
import re
import requests
import hashlib
from datetime import datetime, timezone, date

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
CONGRESS_API_KEY = os.environ.get("CONGRESS_API_KEY", "").strip()

CONGRESS_BASE = "https://api.congress.gov/v3"
BILLS = {
    "H.R. 4393": f"{CONGRESS_BASE}/bill/119/hr/4393",
    "H.Res. 1560": f"{CONGRESS_BASE}/bill/119/hres/1560",
}
POLY_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
DEADLINE = date(2027, 1, 3)
HEADERS = {"User-Agent": "DignityActMonitor/4.0", "Accept": "application/json"}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def get_json(url, params=None):
    response = SESSION.get(url, params=params, timeout=25)
    response.raise_for_status()
    return response.json()


def congress_get(path, extra=None):
    params = {"api_key": CONGRESS_API_KEY, "format": "json"}
    if extra:
        params.update(extra)
    return get_json(path, params)


def get_bill_data(label, url):
    payload = congress_get(url)
    bill = payload.get("bill", {})
    if not bill:
        raise ValueError(f"Resposta sem dados para {label}")
    latest = bill.get("latestAction") or {}
    cosponsors = bill.get("cosponsors") or {}
    return {
        "label": label,
        "title": bill.get("title", label),
        "latest_date": latest.get("actionDate", ""),
        "latest_text": latest.get("text", "Ação mais recente não informada."),
        "cosponsor_count": cosponsors.get("count"),
        "url": bill.get("url") or "",
        "error": None,
    }


def get_legislation():
    if not CONGRESS_API_KEY:
        raise RuntimeError("CONGRESS_API_KEY não está disponível no ambiente.")
    result, errors = {}, []
    for label, url in BILLS.items():
        try:
            item = get_bill_data(label, url)
            try:
                data = congress_get(url + "/actions", {"limit": 250, "sort": "ASC"})
                container = data.get("actions", {})
                actions = container.get("actions", []) if isinstance(container, dict) else container
                item["actions"] = [
                    {"date": a.get("actionDate", ""), "text": a.get("text", "")}
                    for a in actions if isinstance(a, dict) and a.get("text")
                ]
            except Exception as exc:
                item["actions"] = []
                item["actions_error"] = str(exc)[:100]
            result[label] = item
        except Exception as exc:
            errors.append(f"{label}: {str(exc)[:130]}")
            result[label] = {"label": label, "error": str(exc)[:160], "actions": []}
    if all(item.get("error") for item in result.values()):
        raise RuntimeError(" | ".join(errors))
    return result, errors


def walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from walk_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_dicts(value)


def is_dignity_market(title):
    # Match only the actual bill/act in the market title, never a loose description match.
    text = re.sub(r"[^a-z0-9. ]+", " ", str(title).lower())
    patterns = (
        r"\bdignity act\b",
        r"\bdignidad act\b",
        r"\bh\.?r\.?\s*4393\b",
        r"\bhr\s*4393\b",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def parse_poly_yes(market):
    try:
        outcomes = market.get("outcomes", [])
        prices = market.get("outcomePrices", [])
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        for index, outcome in enumerate(outcomes):
            if str(outcome).strip().lower() == "yes" and index < len(prices):
                value = float(prices[index])
                if 0 <= value <= 1:
                    return round(value * 100, 1)
    except (ValueError, TypeError, IndexError, json.JSONDecodeError):
        pass
    return None


def classify_market(title):
    text = str(title).lower()
    if any(term in text for term in (
        "become law", "signed into law", "enacted", "become a law",
        "signed by the president", "becomes law", "granted legal status",
        "grant legal status", "undocumented immigrants be granted"
    )):
        return "law"
    if any(term in text for term in (
        "floor vote", "vote on", "voted on", "house vote", "put to a vote",
        "receive a vote", "considered by the house", "pass the house",
        "pass hr 4393", "pass h.r. 4393"
    )):
        return "vote"
    return None


def is_related_immigration_market(title):
    text = re.sub(r"[^a-z0-9. ]+", " ", str(title).lower())
    return (
        "undocumented immigrants" in text and ("legal status" in text or "granted" in text)
    ) or (
        "dreamers" in text and ("legal status" in text or "granted" in text)
    ) or (
        "work permits" in text and ("undocumented" in text or "immigrants" in text)
    )


def walk_markets_with_context(obj, context=""):
    if isinstance(obj, dict):
        own = " ".join(str(obj.get(k) or "") for k in (
            "question", "title", "name", "description", "eventTitle"
        ))
        combined = (context + " " + own).strip()
        # Search results often put the event title on a parent object and the
        # actual tradable markets below it. Preserve that context.
        if any(k in obj for k in ("outcomes", "outcomePrices", "clobTokenIds")):
            yield obj, combined
        for value in obj.values():
            if isinstance(value, (dict, list)):
                yield from walk_markets_with_context(value, combined)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_markets_with_context(value, context)


def get_polymarket():
    result = {"vote": [], "law": [], "related": [], "errors": []}
    seen = set()
    for query in ("Dignity Act", "DIGNIDAD Act", "H.R. 4393", "Dignity immigration",
                  "undocumented immigrants legal status", "Dreamers legal status"):
        try:
            payload = get_json(POLY_SEARCH_URL, {"q": query})
            for market, context in walk_markets_with_context(payload):
                title = str(market.get("question") or market.get("title") or "").strip()
                searchable = (context + " " + title).strip()
                if not title:
                    continue
                exact = is_dignity_market(searchable)
                related = is_related_immigration_market(searchable)
                category = classify_market(searchable)
                probability = parse_poly_yes(market)
                if probability is not None and (exact or related):
                    bucket = category if exact and category else "related"
                    key = str(market.get("id") or market.get("conditionId") or title)
                    if key not in seen:
                        seen.add(key)
                        result[bucket].append({
                            "question": title,
                            "probability": probability,
                            "url": market.get("url") or market.get("slug") or "",
                        })
        except Exception as exc:
            result["errors"].append(str(exc)[:100])
    return result


def kalshi_probability(market):
    def number(key):
        try:
            value = float(market.get(key))
            return value if 0 <= value <= 1 else None
        except (TypeError, ValueError):
            return None

    bid = number("yes_bid_dollars")
    ask = number("yes_ask_dollars")
    last = number("last_price_dollars")
    if bid is not None and ask is not None and ask >= bid:
        return round(((bid + ask) / 2) * 100, 1), "meio do spread"
    if last is not None:
        return round(last * 100, 1), "último negócio"
    return None, None


def get_kalshi():
    result = {"vote": [], "law": [], "related": [], "errors": []}
    seen = set()

    def add_market(market, event_title=""):
        title = str(market.get("title") or market.get("subtitle") or "").strip()
        searchable = (event_title + " " + title).strip()
        if not title:
            return
        exact = is_dignity_market(searchable)
        related = is_related_immigration_market(searchable)
        category = classify_market(searchable)
        parsed = kalshi_probability(market)
        if parsed[0] is not None and (exact or related):
            bucket = category if exact and category else "related"
            key = str(market.get("ticker") or title)
            if key not in seen:
                seen.add(key)
                result[bucket].append({
                    "question": title,
                    "probability": parsed[0],
                    "basis": parsed[1],
                    "ticker": market.get("ticker", ""),
                    "url": "https://kalshi.com/markets/" + str(market.get("ticker", "")).lower(),
                })

    # This Kalshi contract's official rules explicitly name the Dignity Act
    # as an example of qualifying legalization legislation. It is a proxy,
    # not a contract specifically on H.R. 4393.
    try:
        payload = get_json(KALSHI_BASE + "/events/KXIMMLEGALSTATUS-26NOV",
                           {"with_nested_markets": "true"})
        event = payload.get("event", payload)
        event_title = str(event.get("title") or "Will undocumented immigrants be granted legal status?")
        for market in event.get("markets") or payload.get("markets") or []:
            add_market(market, event_title)
    except Exception as exc:
        result["errors"].append("contrato de legalização: " + str(exc)[:100])

    # Kalshi frequently stores the descriptive event title separately from
    # its child markets. Search events with nested markets first.
    cursor = None
    try:
        for _ in range(30):
            params = {"limit": 200, "with_nested_markets": "true"}
            if cursor:
                params["cursor"] = cursor
            payload = get_json(KALSHI_BASE + "/events", params)
            events = payload.get("events", [])
            for event in events:
                event_title = str(event.get("title") or event.get("sub_title") or "")
                for market in event.get("markets", []) or []:
                    add_market(market, event_title)
            cursor = payload.get("cursor")
            if not cursor or not events:
                break
    except Exception as exc:
        result["errors"].append("eventos: " + str(exc)[:100])

    # Also check the direct market listing, deduplicating event results.
    cursor = None
    try:
        for _ in range(5):
            params = {"status": "open", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            payload = get_json(KALSHI_BASE + "/markets", params)
            markets = payload.get("markets", [])
            for market in markets:
                add_market(market, str(market.get("event_title") or ""))
            cursor = payload.get("cursor")
            if not cursor or not markets:
                break
    except Exception as exc:
        result["errors"].append("mercados: " + str(exc)[:100])
    return result


def estimate(legislation, days_left):
    hr = legislation.get("H.R. 4393", {})
    rule = legislation.get("H.Res. 1560", {})
    if hr.get("error"):
        return None, None, "Estimativa suspensa: não foi possível validar H.R. 4393."

    # Use only each measure's CURRENT latest action. Historical milestones must
    # never be treated as if they happened recently.
    hr_text = (hr.get("latest_text") or "").lower()
    rule_text = (rule.get("latest_text") or "").lower()

    if "became public law" in hr_text:
        return 100.0, 100.0, "O registro oficial indica promulgação."
    if "passed the house" in hr_text:
        return 100.0, 20.0, "H.R. 4393 consta como aprovado na Câmara; restam etapas legislativas."

    adopted = any(term in rule_text for term in (
        "on agreeing to the resolution", "resolution agreed to",
        "agreed to in the house", "agreed to by the house"
    ))
    advanced = any(term in rule_text for term in (
        "reported (amended)", "reported (without amendment)",
        "placed on the calendar", "ordered to be reported"
    ))

    if adopted:
        vote, law = 90.0, 28.0
        reason = "A ação mais recente indica adoção da regra pela Câmara."
    elif advanced:
        vote, law = 55.0, 14.0
        reason = "A ação mais recente indica avanço formal da resolução de procedimento."
    elif rule.get("latest_text"):
        vote, law = 9.0, 1.5
        reason = "A resolução de procedimento existe, mas a ação mais recente ainda não indica sua adoção."
    else:
        vote, law = 3.0, 0.5
        reason = "Não há ação recente validada que indique encaminhamento para votação."

    if days_left <= 14 and vote < 90:
        vote *= 0.55
        law *= 0.55
    elif days_left <= 31 and vote < 90:
        vote *= 0.8
        law *= 0.8
    return round(vote, 1), round(law, 1), reason


def latest_line(item):
    if not item or item.get("error"):
        return "indisponível: " + (item or {}).get("error", "sem dados")
    return f'{item.get("latest_date", "")} — {item.get("latest_text", "")}'.strip(" —")


def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    response = requests.post(url, data={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True,
    }, timeout=25)
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram não confirmou o envio.")


def market_line(items, errors):
    if items:
        return " | ".join(
            f'{item["probability"]:.1f}% ({item["question"][:85]})'
            for item in items[:2]
        )
    if errors:
        return "consulta indisponível"
    return "sem mercado específico localizado"



def load_state():
    try:
        with open(".state/state.json", "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}

def save_state(state):
    os.makedirs(".state", exist_ok=True)
    tmp = ".state/state.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, ".state/state.json")

def get_related_events():
    found, errors = [], []
    since = (datetime.now(timezone.utc) - __import__("datetime").timedelta(days=90)).strftime("%Y-%m-%dT00:00:00Z")
    for endpoint, label in (("/committee-meeting/119/house", "Reunião de comissão"), ("/hearing/119/house", "Audiência")):
        try:
            payload = congress_get(CONGRESS_BASE + endpoint, {"fromDateTime": since, "limit": 250})
            candidates = []
            for value in payload.values():
                if isinstance(value, list):
                    candidates.extend(value)
            for item in candidates:
                blob = json.dumps(item, ensure_ascii=False)
                if related_event_match(blob):
                    found.append({"type": label, "date": item.get("date") or item.get("updateDate") or "",
                                  "title": item.get("title") or item.get("name") or label})
        except Exception as exc:
            errors.append(label + ": " + str(exc)[:90])
    return found[:6], errors

def related_event_match(value):
    t = re.sub(r"[^a-z0-9. ]", " ", str(value).lower())
    return bool(re.search(r"\bh\.?r\.?\s*4393\b|\bhres\.?\s*1560\b|\bdignity act\b|\bdignidad act\b", t))

def main():
    now = datetime.now(timezone.utc)
    days_left = (DEADLINE - now.date()).days
    previous = load_state()

    try:
        legislation, congress_errors = get_legislation()
    except Exception as exc:
        legislation, congress_errors = {}, [str(exc)[:150]]

    poly = get_polymarket()
    kalshi = get_kalshi()

    latest = {
        label: f'{item.get("latest_date","")} — {item.get("latest_text","")}'.strip(" —")
        for label, item in legislation.items()
    }
    hr = legislation.get("H.R. 4393", {})
    rule = legislation.get("H.Res. 1560", {})
    cosponsors = hr.get("cosponsor_count")

    fingerprint = json.dumps({"latest": latest, "cosponsors": cosponsors}, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(fingerprint.encode()).hexdigest()
    changed = digest != previous.get("digest")

    lines = [
        "DIGNITY ACT MONITOR",
        f'{now.strftime("%d/%m/%Y %H:%M UTC")} | Prazo informado: 03/01/2027 ({days_left} dias)',
        "",
        "MERCADOS",
    ]

    market_rows = []
    for platform, data in (("Polymarket", poly), ("Kalshi", kalshi)):
        for category, label in (("vote", "votação específica"), ("law", "aprovação específica"), ("related", "mercado relacionado — não específico")):
            for item in data[category][:3]:
                destination = item.get("url") or (
                    "https://kalshi.com/markets/" + item.get("ticker", "").lower()
                    if platform == "Kalshi" else ""
                )
                market_rows.append(
                    f'{platform} — {label}: {item["probability"]:.1f}% — {item["question"][:110]}'
                    + (f' — {destination}' if destination else "")
                )
    if market_rows:
        lines.extend(market_rows)
    else:
        market_errors = poly["errors"] + kalshi["errors"]
        if market_errors:
            lines.append("Cotações indisponíveis: houve falha na consulta aos mercados.")
        else:
            lines.append("Nenhum mercado específico com cotação foi identificado.")
    lines += ["", "MOVIMENTAÇÃO OFICIAL"]

    for label, item in legislation.items():
        if item.get("error"):
            lines.append(f'{label}: consulta indisponível.')
        else:
            lines.append(f'{label}: {item.get("latest_date","")} — {item.get("latest_text","")}')
    if cosponsors is not None:
        old_count = previous.get("cosponsors")
        if old_count is None or old_count != cosponsors:
            lines.append(f"Copatrocinadores H.R. 4393: {cosponsors}")

    lines += ["", "O QUE ISSO SIGNIFICA"]
    rule_text = (rule.get("latest_text") or "").lower()
    if any(term in rule_text for term in (
        "on agreeing to the resolution", "resolution agreed to",
        "agreed to in the house", "agreed to by the house"
    )):
        lines.append("A resolução de procedimento foi adotada. Isso abre caminho para a etapa de votação, mas não aprova o Dignity Act.")
    elif rule.get("latest_text"):
        lines.append("A resolução de procedimento ainda precisa avançar e ser adotada para viabilizar uma votação do projeto.")
    else:
        lines.append("Não foi possível confirmar o estágio da resolução de procedimento.")

    lines += ["", "MUDANÇAS DESDE A ÚLTIMA EXECUÇÃO"]
    if not previous:
        lines.append("Histórico iniciado; esta execução será a primeira base de comparação.")
    elif changed:
        changed_labels = [k for k, v in latest.items() if previous.get("latest", {}).get(k) != v]
        if changed_labels:
            lines.extend(f"- {k}: {latest[k]}" for k in changed_labels)
        elif previous.get("cosponsors") != cosponsors:
            lines.append(f"Copatrocinadores: {previous.get('cosponsors')} → {cosponsors}")
        else:
            lines.append("Houve alteração nos dados oficiais monitorados.")
    else:
        lines.append("Nenhuma mudança oficial desde a última execução.")

    errors = congress_errors + poly["errors"] + kalshi["errors"]
    if errors:
        lines += ["", "Aviso técnico: uma ou mais fontes de mercado/legislação falharam na consulta."]

    send_telegram("\n".join(lines))
    save_state({
        "digest": digest,
        "latest": latest,
        "cosponsors": cosponsors,
        "updated": now.isoformat(),
    })
    print("Relatório enviado; histórico atualizado.")
if __name__ == "__main__":
    main()
