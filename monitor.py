
import os
import re
import json
import html
import requests
from datetime import datetime, timezone, date
from bs4 import BeautifulSoup

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

POLY_URL = "https://gamma-api.polymarket.com/public-search"
BILL_URL = "https://www.congress.gov/bill/119th-congress/house-bill/4393"

def get_json(url, params=None):
    try:
        r = requests.get(url, params=params, timeout=20)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"Erro consultando {url}: {e}")
        return {}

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

def probability(market):
    try:
        outcomes = market.get("outcomes", [])
        prices = market.get("outcomePrices", [])
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        for i, outcome in enumerate(outcomes):
            if str(outcome).lower() == "yes":
                return float(prices[i]) * 100
    except Exception:
        pass
    return None

def get_polymarket():
    data = get_json(POLY_URL, {"q": "Dignity Act"})
    markets = collect_markets(data)
    results = {"vote": None, "law": None}

    for market in markets:
        question = str(market.get("question", market.get("title", "")))
        description = str(market.get("description", ""))
        text = (question + " " + description).lower()

        if "dignity act" not in text:
            continue

        pct = probability(market)
        if pct is None:
            continue

        if any(x in text for x in [
            "become law", "signed into law", "enacted",
            "signed by the president"
        ]):
            results["law"] = {
                "question": question,
                "probability": pct,
                "url": market.get("url", "")
            }
        elif any(x in text for x in [
            "floor vote", "vote on", "voted on",
            "house vote", "put to a vote"
        ]):
            results["vote"] = {
                "question": question,
                "probability": pct,
                "url": market.get("url", "")
            }

    return results

def get_legislation():
    try:
        r = requests.get(
            BILL_URL,
            timeout=20,
            headers={"User-Agent": "Mozilla/5.0"}
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        text = soup.get_text(" ", strip=True)

        match = re.search(
            r"Latest Action:\s*(.{0,350})",
            text,
            re.IGNORECASE
        )
        latest = match.group(1).strip() if match else "Ação mais recente não identificada automaticamente."

        return text, latest
    except Exception as e:
        return "", f"Falha na consulta ao Congress.gov: {e}"

def estimate(text):
    t = text.lower()

    # Estimativa própria inicial, baseada no estágio legislativo.
    vote = 8.0
    law = 2.0
    reason = "Projeto ainda em estágio inicial, sem votação em plenário confirmada."

    if "passed house" in t or "passed the house" in t:
        vote, law = 100.0, 35.0
        reason = "Projeto aprovado pela Câmara; ainda depende das etapas seguintes."
    elif "placed on the calendar" in t or "scheduled for consideration" in t:
        vote, law = 65.0, 20.0
        reason = "Projeto com consideração legislativa agendada."
    elif "reported by" in t and "committee" in t:
        vote, law = 35.0, 10.0
        reason = "Projeto avançou na comissão."
    elif "discharge petition" in t:
        vote, law = 25.0, 7.0
        reason = "Há tentativa de levar o projeto ao plenário."
    elif "referred to the committee" in t:
        vote, law = 8.0, 2.0

    return vote, law, reason

def fmt_market(market):
    if not market:
        return "Sem mercado equivalente identificado."
    line = f"{market['probability']:.1f}%"
    if market.get("url"):
        line += f' | <a href="{html.escape(market["url"], quote=True)}">Mercado</a>'
    return line

def send_telegram(message):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    r = requests.post(url, data={
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }, timeout=20)
    r.raise_for_status()

def main():
    now = datetime.now(timezone.utc)
    deadline = date(2027, 1, 3)
    days = (deadline - now.date()).days

    markets = get_polymarket()
    bill_text, latest = get_legislation()
    vote_est, law_est, reason = estimate(bill_text)

    vote_market = fmt_market(markets["vote"])
    law_market = fmt_market(markets["law"])

    message = (
        "<b>DIGNITY ACT MONITOR</b>\n"
        f"Atualização: {now.strftime('%d/%m/%Y %H:%M UTC')}\n"
        f"Horizonte: 03/01/2027 ({days} dias restantes)\n\n"
        "<b>1. CHANCE DE VOTAÇÃO</b>\n"
        f"Estimativa própria: <b>{vote_est:.1f}%</b>\n"
        f"Polymarket: {vote_market}\n\n"
        "<b>2. CHANCE DE VIRAR LEI</b>\n"
        f"Estimativa própria: <b>{law_est:.1f}%</b>\n"
        f"Polymarket: {law_market}\n\n"
        "<b>3. CONGRESS.GOV — H.R. 4393</b>\n"
        f"{html.escape(latest[:450])}\n\n"
        "<b>4. LEITURA DO CENÁRIO</b>\n"
        f"{html.escape(reason)}\n\n"
        "<b>5. KALSHI</b>\n"
        "Consulta automatizada suspensa: uso dos dados da API "
        "para este tipo de monitoramento requer autorização da Kalshi.\n\n"
        "<i>Estimativas próprias são heurísticas, não probabilidades "
        "oficiais nem cotações de mercado.</i>"
    )

    send_telegram(message)
    print("Relatório enviado.")

if __name__ == "__main__":
    main()
