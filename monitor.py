import os
import json
import html
import requests
from datetime import datetime, timezone, date

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
CONGRESS_API_KEY = os.environ["CONGRESS_API_KEY"]

CONGRESS_BILL_URL = "https://api.congress.gov/v3/bill/119/hr/4393"
CONGRESS_ACTIONS_URL = CONGRESS_BILL_URL + "/actions"
POLY_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
DEADLINE = date(2027, 1, 3)
HEADERS = {"User-Agent": "DignityActMonitor/1.0 (personal legislative tracking)"}


def get_json(url, params=None):
    response = requests.get(url, params=params, headers=HEADERS, timeout=25)
    response.raise_for_status()
    return response.json()


def collect_markets(obj):
    found = []
    if isinstance(obj, dict):
        if "outcomePrices" in obj and ("question" in obj or "title" in obj):
            found.append(obj)
        for value in obj.values():
            found.extend(collect_markets(value))
    elif isinstance(obj, list):
        for value in obj:
            found.extend(collect_markets(value))
    return found


def yes_probability(market):
    try:
        outcomes = market.get("outcomes", [])
        prices = market.get("outcomePrices", [])
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        for index, outcome in enumerate(outcomes):
            if str(outcome).strip().lower() == "yes":
                return float(prices[index]) * 100
    except (ValueError, TypeError, IndexError, json.JSONDecodeError):
        return None
    return None


def get_polymarket():
    try:
        data = get_json(POLY_SEARCH_URL, {"q": "Dignity Act"})
        markets = collect_markets(data)
        result = {"vote": None, "law": None, "error": None}

        for market in markets:
            question = str(market.get("question") or market.get("title") or "")
            description = str(market.get("description") or "")
            searchable = (question + " " + description).lower()
            if "dignity act" not in searchable:
                continue

            probability = yes_probability(market)
            if probability is None:
                continue

            item = {
                "question": question,
                "probability": probability,
                "url": market.get("url") or ""
            }
            if any(term in searchable for term in (
                "become law", "signed into law", "enacted",
                "signed by the president", "become a law"
            )):
                result["law"] = item
            elif any(term in searchable for term in (
                "floor vote", "vote on", "voted on", "house vote",
                "put to a vote", "receive a vote"
            )):
                result["vote"] = item

        return result
    except Exception as exc:
        return {"vote": None, "law": None, "error": str(exc)[:180]}


def get_legislation():
    params = {"api_key": CONGRESS_API_KEY, "format": "json"}
    try:
        payload = get_json(CONGRESS_BILL_URL, params)
        bill = payload.get(" bill", payload.get("bill", {}))
        if not bill:
            raise ValueError("Resposta da API sem dados do projeto.")

        latest = bill.get("latestAction") or {}
        latest_text = latest.get("text", "Ação mais recente não informada.")
        latest_date = latest.get("actionDate", "")

        action_texts = []
        try:
            actions_payload = get_json(CONGRESS_ACTIONS_URL, {
                **params, "limit": 250, "sort": "ASC"
            })
            action_list = actions_payload.get("actions", {}).get("actions", [])
            action_texts = [
                str(item.get("text", "")) for item in action_list
                if item.get("text")
            ]
        except Exception:
            action_texts = []

        return {
            "title": bill.get("title", "H.R. 4393"),
            "latest_text": latest_text,
            "latest_date": latest_date,
            "all_actions": " ".join(action_texts).lower(),
            "url": bill.get("url", "https://www.congress.gov/bill/119th-congress/house-bill/4393"),
            "error": None
        }
    except Exception as exc:
        return {
            "title": "H.R. 4393",
            "latest_text": "",
            "latest_date": "",
            "all_actions": "",
            "url": "https://www.congress.gov/bill/119th-congress/house-bill/4393",
            "error": str(exc)[:220]
        }


def estimate_probabilities(legislation, days_left):
    if legislation["error"]:
        return None, None, "Estimativa suspensa: não foi possível validar a situação legislativa na API oficial."

    latest = legislation["latest_text"].lower()
    history = legislation["all_actions"]
    combined = latest + " " + history

    if "became public law" in combined or "signed by president" in combined:
        return 100.0, 100.0, "O projeto já consta como lei nas ações oficiais."

    if "passed the house" in combined or "passed house" in combined:
        vote = 100.0
        law = 18.0
        reason = "O projeto já foi aprovado na Câmara; ainda depende das etapas restantes."
    elif any(term in latest for term in ("placed on the calendar", "scheduled for consideration", "providing for consideration")):
        vote, law = 75.0, 22.0
        reason = "Há indicação oficial de encaminhamento para consideração em plenário."
    elif "ordered to be reported" in combined or "reported (amended)" in combined:
        vote, law = 22.0, 5.0
        reason = "O projeto apresenta avanço em comissão, mas não há votação em plenário confirmada."
    elif "discharge petition" in combined:
        vote, law = 15.0, 3.0
        reason = "Há registro de iniciativa para retirar o projeto da comissão."
    else:
        vote, law = 3.0, 0.5
        reason = "O registro oficial não indica agendamento de votação em plenário."

    # O prazo curto reduz as chances quando o projeto ainda não chegou ao calendário.
    if days_left <= 14 and vote < 75:
        vote *= 0.65
        law *= 0.65
    elif days_left <= 31 and vote < 75:
        vote *= 0.85
        law *= 0.85

    return round(vote, 1), round(law, 1), reason


def market_line(market, error):
    if error:
        return "Consulta indisponível nesta execução."
    if not market:
        return "Nenhum mercado equivalente localizado."
    line = f'{market["probability"]:.1f}%'
    if market.get("url"):
        line += "\n" + market["url"]
    return line


def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    response = requests.post(url, data={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True
    }, timeout=25)
    response.raise_for_status()


def main():
    now = datetime.now(timezone.utc)
    days_left = (DEADLINE - now.date()).days

    legislation = get_legislation()
    markets = get_polymarket()
    vote_est, law_est, assessment = estimate_probabilities(legislation, days_left)

    vote_text = "Indisponível" if vote_est is None else f"{vote_est:.1f}%"
    law_text = "Indisponível" if law_est is None else f"{law_est:.1f}%"
    latest_action = legislation["latest_text"] or (
        "Falha na consulta à API oficial: " + legislation["error"]
    )
    if legislation["latest_date"]:
        latest_action = legislation["latest_date"] + " — " + latest_action

    poly_error = markets.get("error")
    report = (
        "DIGNITY ACT MONITOR\n"
        f"Atualização: {now.strftime('%d/%m/%Y %H:%M UTC')}\n"
        f"Prazo: 03/01/2027 | {days_left} dias restantes\n\n"
        "VOTAÇÃO EM PLENÁRIO\n"
        f"Estimativa própria: {vote_text}\n"
        "Polymarket: " + market_line(markets["vote"], poly_error) + "\n\n"
        "VIRAR LEI\n"
        f"Estimativa própria: {law_text}\n"
        "Polymarket: " + market_line(markets["law"], poly_error) + "\n\n"
        "CONGRESS.GOV — H.R. 4393\n"
        f"{latest_action}\n"
        f'{legislation["url"]}\n\n'
        "LEITURA DO CENÁRIO\n"
        f"{assessment}\n\n"
        "KALSHI\n"
        "Não monitorada nesta versão.\n\n"
        "Nota: estimativas próprias são heurísticas baseadas no estágio legislativo e no prazo; não são odds de mercado nem previsões estatísticas calibradas."
    )

    send_telegram(report)
    print("Relatório enviado ao Telegram.")


if __name__ == "__main__":
    main()
