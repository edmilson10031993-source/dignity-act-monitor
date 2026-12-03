import os
import json
import re
import requests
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
        "signed by the president", "becomes law"
    )):
        return "law"
    if any(term in text for term in (
        "floor vote", "vote on", "voted on", "house vote", "put to a vote",
        "receive a vote", "considered by the house", "pass the house"
    )):
        return "vote"
    return None


def get_polymarket():
    result = {"vote": [], "law": [], "errors": []}
    seen = set()
    for query in ("Dignity Act", "DIGNIDAD Act", "H.R. 4393"):
        try:
            payload = get_json(POLY_SEARCH_URL, {"q": query})
            for market in walk_dicts(payload):
                title = str(market.get("question") or market.get("title") or "").strip()
                if not title or not is_dignity_market(title):
                    continue
                category = classify_market(title)
                probability = parse_poly_yes(market)
                if category and probability is not None:
                    key = str(market.get("id") or title)
                    if key not in seen:
                        seen.add(key)
                        result[category].append({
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
    result = {"vote": [], "law": [], "errors": []}
    cursor = None
    try:
        # Public market-data endpoint. No private trading credentials are used.
        for _ in range(5):
            params = {"status": "open", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            payload = get_json(KALSHI_BASE + "/markets", params)
            markets = payload.get("markets", [])
            for market in markets:
                title = str(market.get("title") or market.get("subtitle") or "").strip()
                if not title or not is_dignity_market(title):
                    continue
                category = classify_market(title)
                parsed = kalshi_probability(market)
                if category and parsed[0] is not None:
                    result[category].append({
                        "question": title,
                        "probability": parsed[0],
                        "basis": parsed[1],
                        "ticker": market.get("ticker", ""),
                    })
            cursor = payload.get("cursor")
            if not cursor or not markets:
                break
    except Exception as exc:
        result["errors"].append(str(exc)[:120])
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


def main():
    now = datetime.now(timezone.utc)
    days_left = (DEADLINE - now.date()).days

    try:
        legislation, congress_errors = get_legislation()
    except Exception as exc:
        legislation, congress_errors = {}, [str(exc)[:180]]

    poly = get_polymarket()
    kalshi = get_kalshi()

    vote, law, reason = (
        estimate(legislation, days_left) if legislation
        else (None, None, "Estimativa suspensa: consulta oficial indisponível.")
    )
    vote_text = "indisponível" if vote is None else f"{vote:.1f}%"
    law_text = "indisponível" if law is None else f"{law:.1f}%"

    hr = legislation.get("H.R. 4393", {})
    rule = legislation.get("H.Res. 1560", {})
    cosponsors = hr.get("cosponsor_count")
    cosponsor_text = str(cosponsors) if cosponsors is not None else "não informado pela API"

    lines = [
        "DIGNITY ACT MONITOR",
        f'{now.strftime("%d/%m/%Y %H:%M UTC")} | Prazo: 03/01/2027 ({days_left} dias)',
        "",
        f"Votação em plenário (estimativa própria): {vote_text}",
        "Polymarket: " + market_line(poly["vote"], poly["errors"]),
        "Kalshi: " + market_line(kalshi["vote"], kalshi["errors"]),
        "",
        f"Virar lei (estimativa própria): {law_text}",
        "Polymarket: " + market_line(poly["law"], poly["errors"]),
        "Kalshi: " + market_line(kalshi["law"], kalshi["errors"]),
        "",
        "MOVIMENTAÇÃO OFICIAL",
        "H.R. 4393: " + latest_line(hr),
        "H.Res. 1560 (regra para levar H.R. 4393 ao plenário): " + latest_line(rule),
        f"Copatrocinadores de H.R. 4393: {cosponsor_text}",
        "",
        "LEITURA: " + reason,
        "Mercados só são exibidos quando o título identifica explicitamente Dignity Act, DIGNIDAD Act ou H.R. 4393.",
        "Probabilidades próprias são estimativas heurísticas; preços de mercado não são previsões garantidas.",
    ]

    errors = congress_errors + poly["errors"] + kalshi["errors"]
    if errors:
        lines += ["", "AVISO TÉCNICO: " + " | ".join(errors[:3])]

    send_telegram("\n".join(lines))
    print("Relatório enviado ao Telegram.")


if __name__ == "__main__":
    main()
