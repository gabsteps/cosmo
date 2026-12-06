"""
WebUI (layout do painel): a página renderiza, todo id que o dashboard.js
atualiza existe no HTML, o CSS é servido e as outras páginas continuam de pé.

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_webui_dashboard
"""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from cosmo.interfaces.webui.webui_app import app, STATIC_DIR


JS_ID_CALLS = re.compile(
    r"(?:setText|setMeter|setFlag|setCounter|getElementById)\(\s*\"([\w-]+)\""
)

# Ids montados dinamicamente no JS (`behavior-${key}` e `behavior-${key}-bar`).
DRIVE_IDS = [
    f"behavior-{key}{suffix}"
    for key in ("energy", "boredom", "curiosity", "sociability")
    for suffix in ("", "-bar")
]


def test_dashboard_has_every_id_the_js_updates():

    client = TestClient(app)

    response = client.get("/")

    assert response.status_code == 200

    html = response.text
    js = Path(STATIC_DIR / "js" / "dashboard.js").read_text(encoding="utf-8")

    ids = set(JS_ID_CALLS.findall(js)) | set(DRIVE_IDS)
    missing = sorted(
        element_id
        for element_id in ids
        if f'id="{element_id}"' not in html
    )

    assert not missing, f"ids sem elemento no painel: {missing}"
    assert 'class="page-dashboard"' in html

    for group in (
        "Estado e rosto",
        "Drives e comportamento",
        "Personalidade",
        "Visão e presença",
        "LLM e sistema",
    ):
        assert group in html, group

    print(f"painel: {len(ids)} ids do JS presentes e 5 grupos: ok")


def test_css_is_served_with_imports():

    client = TestClient(app)

    main = client.get("/static/css/webui.css")

    assert main.status_code == 200

    imports = re.findall(r'@import url\("\./([\w.]+)\?v=\w+"\)', main.text)

    assert len(imports) == 7, imports

    for name in imports:
        assert client.get(f"/static/css/{name}").status_code == 200, name

    print("css: webui.css e os 7 imports servidos: ok")


def test_other_pages_still_render():

    client = TestClient(app)

    for path in (
        "/vision",
        "/logs",
        "/events",
        "/memory",
        "/conversations",
        "/status",
    ):
        response = client.get(path)

        assert response.status_code == 200, path
        assert 'class="nav-link' in response.text, path

    print("demais páginas renderizam: ok")


def main():

    test_dashboard_has_every_id_the_js_updates()
    test_css_is_served_with_imports()
    test_other_pages_still_render()

    print("test_webui_dashboard: OK")


if __name__ == "__main__":
    main()
