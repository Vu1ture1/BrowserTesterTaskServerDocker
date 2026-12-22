import json
import re
import time

import pytest
import requests
from bs4 import BeautifulSoup

from test_companies_integration import csv_bytes, get_company, import_csv
from test_docker_integration import SERVER, company, compose, http, psql, sample_video, stack, upload


@pytest.fixture
def registered_company(company):
    import_csv(csv_bytes(f"x;{company};;;;;;;"))
    try:
        yield company
    finally:
        psql("DELETE FROM companies WHERE company_name = '{}'".format(company))


def make_link(name, *args):
    return compose("exec", "-T", "web", "python", "make_video_links.py",
                   "--company", name, "--base-url", SERVER, *args)


def issue_link(name):
    line = make_link(name)
    assert line.startswith(name + ": ")
    url = line.split(": ", 1)[1]
    assert re.fullmatch(re.escape(SERVER) + r"/watch[?]id=[0-9a-f]{64}", url)
    return url, url.partition("?id=")[2]


def progress(token, seconds, content_type="application/json"):
    response = requests.post(
        SERVER + "/watch_progress", data=json.dumps({"token": token, "seconds": seconds}),
        headers={"Content-Type": content_type}, timeout=15,
    )
    return response.status_code, response.json()


def test_token_and_player(registered_company, sample_video):
    name = registered_company
    assert make_link(name) == ""
    assert upload(name, sample_video)[0] == 200
    url, token = issue_link(name)
    assert make_link(name) == ""
    assert make_link(name, "--force") == name + ": " + url
    status, headers, body = http("GET", url)
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    soup = BeautifulSoup(body, "html.parser")
    assert soup.video.has_attr("controls")
    source = soup.video.source
    assert source["type"] == "video/webm"
    assert source["src"].endswith(".webm")
    assert soup.select_one("#endscreen").has_attr("hidden")
    assert soup.select_one("#endscreen a")["href"] == "https://demo.magento.qaddress.com"
    status, _, partial = http("GET", source["src"], headers={"Range": "bytes=0-15"})
    assert status == 206 and partial == sample_video[:16]
    status, company_data = get_company(name)
    assert status == 200 and company_data["video_opened"] == 0 and "link_token" not in company_data
    expected = compose("exec", "-T", "web", "python", "-c",
                       "import hashlib,hmac,os,sys; print(hmac.new(os.environ['VIDEO_LINK_SECRET'].encode(), sys.argv[1].encode(), hashlib.sha256).hexdigest())",
                       str(company_data["id"]))
    assert token == expected
    # Media created through a different origin must still be reachable at the
    # current watch host.
    status, _, external_body = http("GET", url, headers={"Host": "video.example.test"})
    assert status == 200
    assert BeautifulSoup(external_body, "html.parser").video.source["src"].startswith("/media/")
    assert http("GET", "/watch?id=" + str(company_data["id"]))[0] == 404
    assert http("GET", "/watch?id=" + "0" * 64)[0] == 404
    assert http("GET", "/watch")[0] == 400
    assert http("GET", "/watch?id=%20")[0] == 400


def test_progress_and_rotation(registered_company, sample_video):
    name = registered_company
    assert upload(name, sample_video)[0] == 200
    url, token = issue_link(name)
    assert progress(token, 5)[0] == 200
    assert get_company(name)[1]["video_opened"] == 0
    assert progress(token, 5.6)[1]["video_opened"] == 5
    assert progress(token, 15.9)[1]["video_opened"] == 15
    assert progress(token, 8.0, "text/plain")[1]["video_opened"] == 15
    for invalid in (True, None, "8", -1, float("nan"), float("inf")):
        assert progress(token, invalid)[0] == 400
    assert progress("0" * 64, 3)[0] == 404
    assert progress("0" * 64, 10)[0] == 404
    assert progress(token, 10**100)[1]["video_opened"] == 86400

    rotated = compose("exec", "-T", "-e", "VIDEO_LINK_SECRET=task6-test-key-rotation",
                      "web", "python", "make_video_links.py", "--company", name,
                      "--base-url", SERVER, "--force").split(": ", 1)[1]
    assert rotated != url
    assert http("GET", url)[0] == 404
    assert http("GET", rotated)[0] == 200
    assert progress(token, 12)[0] == 404


def wait_for_view(name, minimum, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = get_company(name)[1]["video_opened"]
        if value >= minimum:
            return value
        time.sleep(0.2)
    return get_company(name)[1]["video_opened"]


def test_browser_playback_and_unload(registered_company):
    playwright = pytest.importorskip("playwright.sync_api")
    import base64
    import uuid

    name = registered_company
    temp = f"/tmp/watch_it_{uuid.uuid4().hex}.webm"
    try:
        compose("exec", "-T", "worker", "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "testsrc2=size=320x200:rate=15", "-t", "14", "-c:v", "libvpx-vp9",
                "-deadline", "realtime", temp)
        data = compose("exec", "-T", "worker", "python", "-c",
                       "import base64,sys; print(base64.b64encode(open(sys.argv[1],'rb').read()).decode())", temp)
        assert upload(name, base64.b64decode(data))[0] == 200
    finally:
        compose("exec", "-T", "worker", "rm", "-f", temp)
    url, _ = issue_link(name)

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.goto(url)
            video = page.locator("video")
            page.wait_for_function("document.querySelector('video').readyState >= 2")
            assert page.locator("#endscreen").is_hidden()
            video.evaluate("v => v.play()")
            page.wait_for_timeout(2300)
            video.evaluate("v => v.pause()")
            page.wait_for_timeout(3000)
            video.evaluate("v => {v.currentTime = 6}")
            page.wait_for_function("!document.querySelector('video').seeking")
            video.evaluate("v => v.play()")
            page.wait_for_timeout(4100)
            page.close()
            observed = wait_for_view(name, 6)
            assert 6 <= observed <= 8, observed

            page = context.new_page()
            page.goto(url)
            video = page.locator("video")
            page.wait_for_function("document.querySelector('video').readyState >= 2")
            video.evaluate("v => {v.currentTime = v.duration - 9}")
            page.wait_for_function("!document.querySelector('video').seeking")
            video.evaluate("v => v.play()")
            page.locator("#endscreen").wait_for(state="visible", timeout=16000)
            assert page.locator("#endscreen a").inner_text() == "Try our Demo Shop"
            assert page.locator("#endscreen a").get_attribute("href") == "https://demo.magento.qaddress.com"
            assert 8 <= wait_for_view(name, 8) <= 10
            page.close()
            context.close()
        finally:
            browser.close()
