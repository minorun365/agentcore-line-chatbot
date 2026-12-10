"""ページを開いて操作し、読む道具。AgentCore のブラウザ（AWS 側で動く隔離されたブラウザ）へ Playwright でつなぐ。

1回の呼び出しの中で、開く → 入力する → 押す → 読む、を続けて行える（サイト内検索、絞り込み、次のページ、タブの切り替え）。
呼び出しごとに新しいブラウザなので、続きの操作は URL と手順を渡し直す。
ログインのいらないページだけ。認証情報は持たせておらず、送信・購入・予約の確定のような取り消せない操作はしない。
"""

import json
import os
import re

from strands import tool

REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
TEXT_LIMIT = 6000
LINK_LIMIT = 25

MAX_STEPS = 12
CONTROLS_LIMIT = 20
CONTROLS_JS = """() => [...document.querySelectorAll('input:not([type=hidden]), textarea, select, button, [role=button], [role=tab]')]
  .filter(e => e.offsetParent !== null)
  .map(e => {
    const tag = e.tagName.toLowerCase();
    const label = (e.getAttribute('aria-label') || e.placeholder || e.innerText || e.value || e.name || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
    return [tag === 'input' ? 'input[' + (e.type || 'text') + ']' : tag, label];
  })
  .filter(([, label]) => label)"""
FORBIDDEN = ("購入", "注文を確定", "予約を確定", "送信", "支払", "決済", "申し込", "退会", "削除", "ログイン", "サインイン")
LINKS_JS = """() => [...document.querySelectorAll('a[href]')]
  .map(a => [a.innerText.trim().replace(/\\s+/g, ' ').slice(0, 60), a.href])
  .filter(([t, h]) => t && h.startsWith('http'))"""


def clean_url(url: str) -> str:
    url = url.strip()
    if not re.match(r"^https?://[^\s/]+", url):
        raise ValueError("URL は http:// か https:// で始まるものを指定してください")
    return url


def target(page, step: dict):
    """手順の相手（押す・入れる先）を、見えている文字・ラベル・CSS セレクタのどれかで決める。"""
    if step.get("selector"):
        return page.locator(step["selector"]).first
    if step.get("label"):
        by_label = page.get_by_label(step["label"])
        return (by_label if by_label.count() else page.get_by_placeholder(step["label"])).first
    if step.get("text"):
        return page.get_by_text(step["text"], exact=False).first
    raise ValueError("selector・label・text のどれかを指定してください")


def check_step(step: dict) -> str:
    """手順を確かめて、正しければ空文字、だめなら理由を返す。取り消せない操作に見えるものは断る。"""
    action = step.get("action", "")
    if action not in ("click", "fill", "press", "select", "wait", "scroll", "goto", "back"):
        return f"知らない操作です（{action}）"
    words = " ".join(str(step.get(k, "")) for k in ("text", "label", "selector"))
    if action == "click" and any(w in words for w in FORBIDDEN):
        return f"「{words.strip()}」は取り消せない操作かログインに見えるので押しません"
    if action == "goto":
        clean_url(step.get("url", ""))
    return ""


def run_step(page, step: dict) -> str:
    action = step["action"]
    if action == "click":
        target(page, step).click(timeout=8000)
    elif action == "fill":
        target(page, step).fill(str(step.get("value", "")), timeout=8000)
    elif action == "select":
        target(page, step).select_option(label=str(step.get("value", "")), timeout=8000)
    elif action == "press":
        page.keyboard.press(str(step.get("key", "Enter")))
    elif action == "scroll":
        page.mouse.wheel(0, 2500)
    elif action == "goto":
        page.goto(clean_url(step["url"]), wait_until="domcontentloaded", timeout=30000)
    elif action == "back":
        page.go_back(wait_until="domcontentloaded", timeout=15000)
    elif action == "wait":
        page.wait_for_timeout(min(int(step.get("ms", 1500)), 5000))
        return "待ちました"
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:  # noqa: BLE001  ページの移動が無い操作では待つものが無い
        pass
    page.wait_for_timeout(1200)
    return "済み"


def describe_step(step: dict) -> str:
    what = step.get("text") or step.get("label") or step.get("selector") or step.get("url") or step.get("key") or ""
    value = f"＝「{step['value']}」" if "value" in step else ""
    return f"{step.get('action')} {what}{value}".strip()


def summarize(title: str, final_url: str, text: str, links: list, controls=(), log=()) -> str:
    """ページの中身を、モデルへ渡す長さに整える。"""
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()
    cut = "\n…（長いので途中まで）" if len(text) > TEXT_LIMIT else ""
    seen, lines = set(), []
    for label, href in links:
        if href in seen:
            continue
        seen.add(href)
        lines.append(f"・{label} {href}")
        if len(lines) >= LINK_LIMIT:
            break
    link_block = "\n\n【ページ内のリンク】\n" + "\n".join(lines) if lines else ""
    seen_controls, control_lines = set(), []
    for kind, label in controls:
        if (kind, label) in seen_controls:
            continue
        seen_controls.add((kind, label))
        control_lines.append(f"・{kind} {label}")
        if len(control_lines) >= CONTROLS_LIMIT:
            break
    control_block = "\n\n【入力欄とボタン】\n" + "\n".join(control_lines) if control_lines else ""
    log_block = "【手順】\n" + "\n".join(log) + "\n\n" if log else ""
    return f"{log_block}【タイトル】{title}\n【URL】{final_url}\n\n{text[:TEXT_LIMIT]}{cut}{link_block}{control_block}"


@tool
def browse_page(url: str, steps: list[dict] | None = None) -> str:
    """ブラウザでページを開き、必要なら操作してから、タイトル・本文・リンク・入力欄とボタンを読む。検索結果の要約では足りないとき、特定のページの中身（営業時間・料金・在庫・空き状況・お知らせ・時刻表）を確かめたいときに使う。サイト内検索・絞り込み・タブの切り替え・次のページも steps でできる。

    Args:
        url: 最初に開くページの URL（http:// か https://）
        steps: 開いたあとに順に行う操作（無ければ開いて読むだけ。12個まで）。1つずつ次の形の辞書にする。
            {"action": "fill", "label": "キーワード", "value": "江ノ島"}  入力欄へ入れる（label は欄のラベルか薄く出ている例文）
            {"action": "press", "key": "Enter"}  キーを押す
            {"action": "click", "text": "次へ"}  見えている文字で押す（text の代わりに label・selector でもよい）
            {"action": "select", "label": "都道府県", "value": "神奈川県"}  選択肢を選ぶ
            {"action": "scroll"} / {"action": "wait", "ms": 2000} / {"action": "back"} / {"action": "goto", "url": "https://..."}
            ログイン・購入・予約や申込の確定・送信は押さない。
    """
    try:
        url = clean_url(url)
        steps = list(steps or [])[:MAX_STEPS]
        for step in steps:
            if not isinstance(step, dict):
                return "steps は辞書の並びで渡してください"
            reason = check_step(step)
            if reason:
                return f"この手順はできません：{reason}"
    except ValueError as e:
        return str(e)
    # 起動が重いので、使うときにだけ読み込む
    from bedrock_agentcore.tools.browser_client import browser_session
    from playwright.sync_api import sync_playwright

    log = []
    try:
        with browser_session(REGION) as client:
            ws_url, headers = client.generate_ws_headers()
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(ws_url, headers=headers)
                try:
                    context = browser.contexts[0]
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)  # 後から描かれる本文を少し待つ
                    for i, step in enumerate(steps, 1):
                        try:
                            result = run_step(page, step)
                        except Exception as e:  # noqa: BLE001  1つ失敗しても、その時点のページは読んで返す
                            log.append(f"{i}. {describe_step(step)} → できませんでした（{type(e).__name__}）。ここで止めました")
                            break
                        log.append(f"{i}. {describe_step(step)} → {result}")
                    if len(context.pages) > 1:  # 新しいタブで開いたら、そちらを読む
                        page = context.pages[-1]
                        page.wait_for_load_state("domcontentloaded", timeout=10000)
                    print(json.dumps({"event": "browse", "steps": len(steps), "done": sum("→ 済み" in x for x in log)}))
                    return summarize(page.title(), page.url,
                                     page.evaluate("() => document.body ? document.body.innerText : ''"),
                                     page.evaluate(LINKS_JS), page.evaluate(CONTROLS_JS), log)
                finally:
                    browser.close()
    except Exception as e:
        return f"ページを開けませんでした（{type(e).__name__}: {str(e)[:200]}）"


ALL = [browse_page]
