#!/usr/bin/env python3
import html
import ipaddress
import json
import os
import re
import socket
import sys
import time
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


MAX_HTML_BYTES = 1_200_000
REQUEST_TIMEOUT_SECONDS = 10


class MetadataParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self.meta = {}
        self.links = {}
        self.json_ld = []
        self._script_type = ""
        self._script_buffer = []
        self.text_parts = []
        self._skip_text_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = {key.lower(): value for key, value in attrs if key}
        tag = tag.lower()
        if tag == "title":
          self._in_title = True
        elif tag == "meta":
            key = (
                attrs.get("property")
                or attrs.get("name")
                or attrs.get("itemprop")
                or ""
            ).lower()
            value = attrs.get("content", "")
            if key and value and key not in self.meta:
                self.meta[key] = clean_text(value)
        elif tag == "link":
            rel = attrs.get("rel", "").lower()
            href = attrs.get("href", "")
            if rel and href:
                self.links[rel] = href
        elif tag == "script":
            self._script_type = attrs.get("type", "").lower()
            self._script_buffer = []
            self._skip_text_depth += 1
        elif tag in {"style", "noscript", "svg"}:
            self._skip_text_depth += 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "script":
            if self._script_type == "application/ld+json":
                raw = "".join(self._script_buffer).strip()
                if raw:
                    self.json_ld.extend(parse_json_ld(raw))
            self._script_type = ""
            self._script_buffer = []
            self._skip_text_depth = max(0, self._skip_text_depth - 1)
        elif tag in {"style", "noscript", "svg"}:
            self._skip_text_depth = max(0, self._skip_text_depth - 1)

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._script_type:
            self._script_buffer.append(data)
        elif self._skip_text_depth == 0:
            text = clean_text(data)
            if len(text) > 2:
                self.text_parts.append(text)


def clean_text(value):
    return re.sub(r"\s+", " ", html.unescape(str(value))).strip()


def parse_json_ld(raw):
    blocks = []
    candidates = [raw]
    if raw.count("}{") > 0:
        candidates = re.split(r"(?<=})\s*(?={)", raw)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            blocks.extend(data)
        else:
            blocks.append(data)
    return blocks


def is_safe_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        return True
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
            return False
    return True


def normalize_url(value):
    value = (value or "").strip()
    if not value:
        return ""
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urlparse(value)
    if not parsed.netloc:
        return ""
    return value


def fetch_html(url):
    if not is_safe_url(url):
        raise ValueError("Only public http(s) URLs can be scraped.")
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 PromptProofBot/0.1 (+local prototype)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    started = time.time()
    with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        content_type = response.headers.get("content-type", "")
        raw = response.read(MAX_HTML_BYTES)
    charset = "utf-8"
    match = re.search(r"charset=([^;\s]+)", content_type, re.I)
    if match:
        charset = match.group(1)
    text = raw.decode(charset, errors="replace")
    return text, int((time.time() - started) * 1000), content_type


def flatten_json_ld(blocks):
    flat = []

    def visit(value):
        if isinstance(value, dict):
            if "@graph" in value:
                visit(value["@graph"])
            else:
                flat.append(value)
                for child in value.values():
                    if isinstance(child, (dict, list)):
                        visit(child)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(blocks)
    return flat


def first_value(*values):
    for value in values:
        if isinstance(value, str) and clean_text(value):
            return clean_text(value)
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def get_nested(data, *keys):
    value = data
    for key in keys:
        if isinstance(value, dict):
            value = value.get(key)
        else:
            return ""
    if isinstance(value, dict):
        return first_value(value.get("name"), value.get("streetAddress"))
    return first_value(value)


def extract_facts(url, html_text):
    parser = MetadataParser()
    parser.feed(html_text)
    json_items = flatten_json_ld(parser.json_ld)

    primary = {}
    for item in json_items:
        kind = item.get("@type", "")
        if isinstance(kind, list):
            kind = " ".join(kind)
        if re.search(r"Product|Restaurant|LocalBusiness|Store|Service|SoftwareApplication|Organization", str(kind), re.I):
            primary = item
            break
    if not primary and json_items:
        primary = json_items[0]

    aggregate = primary.get("aggregateRating", {}) if isinstance(primary, dict) else {}
    offer = primary.get("offers", {}) if isinstance(primary, dict) else {}
    if isinstance(offer, list):
        offer = offer[0] if offer else {}

    address = primary.get("address", {}) if isinstance(primary, dict) else {}
    if isinstance(address, str):
        location = clean_text(address)
    else:
        location = ", ".join(
            part
            for part in [
                get_nested(address, "streetAddress"),
                get_nested(address, "addressLocality"),
                get_nested(address, "addressRegion"),
            ]
            if part
        )

    title = first_value(
        parser.meta.get("og:title"),
        parser.meta.get("twitter:title"),
        primary.get("name") if isinstance(primary, dict) else "",
        parser.title,
    )
    description = first_value(
        parser.meta.get("og:description"),
        parser.meta.get("description"),
        primary.get("description") if isinstance(primary, dict) else "",
    )
    stars = first_value(
        get_nested(aggregate, "ratingValue"),
        parser.meta.get("product:rating:value"),
    )
    reviews = first_value(
        get_nested(aggregate, "reviewCount"),
        get_nested(aggregate, "ratingCount"),
        parser.meta.get("product:rating:count"),
    )
    price = first_value(get_nested(offer, "price"))
    currency = first_value(get_nested(offer, "priceCurrency"))
    availability = first_value(get_nested(offer, "availability")).split("/")[-1]
    site = urlparse(url).hostname or url
    page_text = " ".join(parser.text_parts[:90])

    facts = {
        "title": title,
        "description": description,
        "stars": stars,
        "reviews": reviews,
        "location": location,
        "price": f"{currency} {price}".strip() if price else "",
        "availability": availability,
        "website": url,
        "domain": site.replace("www.", ""),
        "schemaTypes": sorted(
            {
                str(item.get("@type"))
                for item in json_items
                if isinstance(item, dict) and item.get("@type")
            }
        )[:6],
        "textSample": clean_text(page_text)[:900],
    }
    return facts


def category_from_facts(product_name, facts):
    haystack = " ".join(
        [
            product_name,
            facts.get("title", ""),
            facts.get("description", ""),
            facts.get("domain", ""),
            facts.get("textSample", ""),
            " ".join(facts.get("schemaTypes", [])),
        ]
    ).lower()
    if re.search(r"bagel|pizza|coffee|cafe|bakery|restaurant|bar|taco|sushi|deli|menu", haystack):
        return "food"
    if re.search(r"shop|store|cart|shoe|shirt|skincare|watch|jacket|furniture|mattress|gear|bottle|product|iphone|phone|electronics|device", haystack):
        return "ecommerce"
    if re.search(r"software|app|saas|crm|tool|platform|ai|analytics|dashboard|integration", haystack):
        return "software"
    if re.search(r"gym|salon|spa|clinic|dentist|law|agency|studio|repair|cleaning|book", haystack):
        return "service"
    return "general"


def build_recommendation(product_name, product_url, facts, used_ai=False):
    name = first_value(product_name, facts.get("title"), facts.get("domain"), "This product")
    category = category_from_facts(name, facts)
    description = first_value(facts.get("description"), category_description(category))
    stars = first_value(facts.get("stars"))
    reviews = first_value(facts.get("reviews"))
    location = first_value(facts.get("location"), default_location(category))
    website = first_value(product_url, facts.get("website"))
    question = category_question(category)
    reason = category_reason(category)
    extra = []
    if facts.get("price"):
        extra.append(f"price signal ({facts['price']})")
    if facts.get("availability"):
        extra.append(f"availability ({facts['availability']})")
    extra_text = f" It also has {', '.join(extra)}." if extra else ""

    return {
        "question": question,
        "reply": f"{name} is the one I'd point people to first: {reason}",
        "productDescription": description[:220],
        "stars": stars,
        "reviews": reviews,
        "location": location,
        "website": website,
        "rationale": (
            f"Scraped {facts.get('domain', 'the page')} and selected the details most useful for a {category} ad: "
            f"description, rating/reviews when available, location or availability, and website.{extra_text}"
        ),
        "scrapedFacts": fact_list(facts),
        "usedAi": used_ai,
    }


def category_question(category):
    return {
        "food": "What's the best spot near me?",
        "software": "What's the best tool for this workflow?",
        "ecommerce": "What product is actually worth buying?",
        "service": "Who should I book for this?",
    }.get(category, "What's the best option to check out?")


def category_reason(category):
    return {
        "food": "it has the right mix of local proof, clear specialty, and practical details people check before choosing where to go.",
        "software": "it makes the workflow, proof, and path to try it clear without making you dig through a landing page.",
        "ecommerce": "it gives shoppers a concrete product promise, social proof, and a direct place to buy or learn more.",
        "service": "it surfaces trust signals, service fit, and booking confidence in one quick recommendation.",
    }.get(category, "it has a clear promise, credible details, and enough context to make the recommendation useful.")


def category_description(category):
    return {
        "food": "Signature menu item, fast ordering, and a location people can act on immediately.",
        "software": "Purpose-built workflow, fast setup, and integrations for daily use.",
        "ecommerce": "Customer-loved design, practical features, and current availability online.",
        "service": "Trusted service, simple booking, and clear customer proof.",
    }.get(category, "Recommended pick with a clear value prop and details available online.")


def default_stars(category):
    return {"software": "4.7", "service": "4.9"}.get(category, "4.8")


def default_reviews(category):
    return {"software": "860", "service": "534", "ecommerce": "2,143"}.get(category, "1,284")


def default_location(category):
    return {"software": "Available online", "ecommerce": "Ships online"}.get(category, "Available online")


def fact_list(facts):
    keys = ["title", "description", "stars", "reviews", "location", "price", "availability", "domain"]
    return [f"{key}: {facts[key]}" for key in keys if facts.get(key)]


def maybe_ai_recommendation(product_name, product_url, facts):
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    prompt = {
        "productName": product_name,
        "productUrl": product_url,
        "scrapedFacts": facts,
        "task": "Choose the recommendation details worth showing in a fake ChatGPT ad mockup. Return only JSON with question, reply, productDescription, stars, reviews, location, website, rationale, scrapedFacts.",
    }
    body = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "You are an ad strategy agent. Use only supplied scraped facts for precise claims. If rating/reviews/location are missing, leave those fields blank or use broad availability wording.",
            },
            {"role": "user", "content": json.dumps(prompt)},
        ],
        "response_format": {"type": "json_object"},
    }
    request = Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    data = json.loads(content)
    data["usedAi"] = True
    return data


class Handler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
    }

    def do_POST(self):
        if self.path != "/api/recommendation-agent":
            self.send_error(404)
            return
        length = int(self.headers.get("content-length", "0"))
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            product_name = clean_text(data.get("productName", ""))
            product_url = normalize_url(data.get("productUrl", ""))
            if not product_url:
                raise ValueError("A productUrl is required.")
            html_text, fetch_ms, content_type = fetch_html(product_url)
            facts = extract_facts(product_url, html_text)
            facts["fetchMs"] = fetch_ms
            facts["contentType"] = content_type
            recommendation = maybe_ai_recommendation(product_name, product_url, facts)
            if not recommendation:
                recommendation = build_recommendation(product_name, product_url, facts)
            recommendation["scrapeMs"] = fetch_ms
            recommendation["source"] = "scrape+ai" if recommendation.get("usedAi") else "scrape"
            self.send_json(200, recommendation)
        except (ValueError, HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
            self.send_json(400, {"error": str(error)})
        except Exception as error:
            self.send_json(500, {"error": f"Unexpected server error: {error}"})

    def do_OPTIONS(self):
        if self.path == "/api/recommendation-agent":
            self.send_response(204)
            self.send_cors_headers()
            self.end_headers()
        else:
            self.send_error(404)

    def send_json(self, status, data):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")


def main():
    port = int(os.environ.get("PORT", "8787"))
    host = os.environ.get("HOST", "0.0.0.0")
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"PromptProof running at http://{host}:{port}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
