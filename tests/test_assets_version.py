"""Each page and response says which version of the static files it was
made with, so a tab opened before an upgrade loads its next page in full
(assets_version.js) and gets the new styles and scripts."""


def test_pages_and_responses_carry_the_assets_version(app, client):
    version = app.config["OH_ASSETS_VERSION"]
    assert version
    page = client.get("/login", follow_redirects=True)
    assert page.headers["X-OpenHangar-Assets"] == version
    assert f'<meta name="oh-assets" content="{version}">' in page.text
    assert "js/assets_version.js" in page.text
    assert client.get("/health").headers["X-OpenHangar-Assets"] == version
