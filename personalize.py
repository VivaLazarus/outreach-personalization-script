import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

import gspread
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from openai import OpenAI
from playwright.sync_api import sync_playwright

load_dotenv()

SPREADSHEET_ID = "1KaHtaqUBlKSb6gOmSB4HgNWhsOMn-q20ADm6uUh-pnc"
CREDENTIALS_FILE = "credentials.json"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
PERSONALIZATION_COL = 6
MAX_PAGES = 4
TEXT_PER_PAGE = 1500
COMPANY_WORKERS = 5   # параллельных компаний
PAGE_WORKERS = 6      # параллельных страниц на компанию

PRIORITY_PATHS = [
    "/about", "/about-us", "/o-nas", "/o-kompanii",
    "/products", "/produkty", "/solutions", "/reshenia",
    "/services", "/uslugi", "/cases", "/clients", "/blog",
]

LINK_KEYWORDS = [
    "about", "product", "solution", "service", "case",
    "client", "blog", "o-nas", "uslugi", "reshenia", "kejsy",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}

PROMPT = """\
Твоя задача — создать персонализацию для холодной B2B email-рассылки.

Персонализация вставляется в 3 места:
- "Заметил, что у вас {{персонализация}}"
- "идеи под {{персонализация}}"
- "гипотезы под {{персонализация}}"

Требования:
- 1 строка, до 12 слов
- без "вы", "у вас", "компания"
- без глаголов "предлагает", "занимается", "разрабатывает"
- не предложение, а фраза
- структура: [действие/процесс] + [контекст B2B / клиенты / сегмент]

Хорошие примеры:
- развитие SaaS-продукта и работа с B2B-клиентами
- внедрение IT-решений и работа с корпоративными клиентами
- привлечение клиентов через digital-каналы в B2B-сегменте

Плохие примеры:
- компания занимается разработкой ПО
- вы предлагаете решения
- разработка программного обеспечения (слишком общее)

Self-check: фраза должна нормально звучать после "Заметил, что у вас...", "идеи под..." и "гипотезы под...". Если нет — перепиши.

Компания: {company}
Текст с сайта:
{text}

Ответ: только 1 строка без пояснений.\
"""


def get_html(url: str) -> str:
    try:
        r = requests.get(url, timeout=8, headers=HEADERS)
        if r.status_code == 200:
            r.encoding = r.apparent_encoding
            return r.text
    except Exception:
        pass
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, timeout=12000, wait_until="domcontentloaded")
            html = page.content()
            browser.close()
            return html
    except Exception:
        return ""


def to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    return soup.get_text(separator=" ", strip=True)[:TEXT_PER_PAGE]


def internal_links(html: str, base: str) -> list[str]:
    domain = urlparse(base).netloc
    seen, links = set(), []
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        url = urljoin(base, a["href"]).split("?")[0].split("#")[0]
        if urlparse(url).netloc == domain and url not in seen:
            if any(kw in a["href"].lower() for kw in LINK_KEYWORDS):
                seen.add(url)
                links.append(url)
    return links


def fetch_url(url: str) -> str:
    return to_text(get_html(url))


def collect_text(base_url: str) -> str:
    base_url = base_url.rstrip("/")

    main_html = get_html(base_url)
    main_text = to_text(main_html)

    candidates = [base_url + p for p in PRIORITY_PATHS]
    if main_html:
        candidates += internal_links(main_html, base_url)

    pages = [main_text] if main_text else []

    with ThreadPoolExecutor(max_workers=PAGE_WORKERS) as ex:
        futures = {ex.submit(fetch_url, url): url for url in candidates}
        for future in as_completed(futures):
            if len(pages) >= MAX_PAGES:
                break
            try:
                text = future.result()
                if len(text) > 200:
                    pages.append(text)
            except Exception:
                pass

    return "\n\n---\n\n".join(pages[:MAX_PAGES])


def call_llm(client: OpenAI, company: str, text: str) -> str:
    for attempt in range(3):
        try:
            response = client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                max_tokens=60,
                messages=[{"role": "user", "content": PROMPT.format(company=company, text=text[:5000])}],
            )
            return response.choices[0].message.content.strip()
        except Exception as e:
            if "429" in str(e) and attempt < 2:
                time.sleep(10)
            else:
                raise
    return ""


def process_company(row_index: int, company: str, website: str, client: OpenAI) -> tuple[int, str]:
    print(f"[{row_index-1}] {company}")
    text = collect_text(website)
    if not text:
        return row_index, "Не удалось загрузить сайт."
    result = call_llm(client, company, text)
    print(f"  => {result}")
    return row_index, result


def get_sheet():
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
    return gspread.authorize(creds).open_by_key(SPREADSHEET_ID).sheet1


def main():
    client = OpenAI(api_key=os.getenv("GROQ_API_KEY"), base_url="https://api.groq.com/openai/v1")
    sheet = get_sheet()
    rows = sheet.get_all_values()

    if not rows[0] or len(rows[0]) < PERSONALIZATION_COL or rows[0][PERSONALIZATION_COL - 1] != "Персонализация":
        sheet.update_cell(1, PERSONALIZATION_COL, "Персонализация")

    tasks = []
    for i, row in enumerate(rows[1:], start=2):
        current = row[PERSONALIZATION_COL - 1] if len(row) >= PERSONALIZATION_COL else ""
        if current and current != "Не удалось загрузить сайт.":
            continue
        company = row[2] if len(row) > 2 else ""
        website = row[4] if len(row) > 4 else ""
        if company and website:
            tasks.append((i, company, website))

    with ThreadPoolExecutor(max_workers=COMPANY_WORKERS) as ex:
        futures = {ex.submit(process_company, i, c, w, client): i for i, c, w in tasks}
        for future in as_completed(futures):
            try:
                row_index, result = future.result()
                sheet.update_cell(row_index, PERSONALIZATION_COL, result)
            except Exception as e:
                print(f"  ошибка: {e}")

    print(f"\nГотово: обработано {len(tasks)} строк.")


if __name__ == "__main__":
    main()
