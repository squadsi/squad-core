"""
integrations/figma.py — Figma design extractor for Squad agents.

Fetches design data (layout, styles, component tree) from Figma URLs
using the Figma REST API. Per-tenant API keys stored in DB.

Environment variables:
    FIGMA_API_KEY — Fallback Figma Personal Access Token.
                    Per-tenant keys from Integrations UI take priority.
"""
import json
import os
import re

import httpx

FIGMA_API_BASE = "https://api.figma.com/v1"
FIGMA_API_KEY = os.getenv("FIGMA_API_KEY", "")


def _get_api_key() -> str:
    """
    Resolve the Figma API key.
    Priority: database (per-tenant via Integrations UI) → env var.
    """
    try:
        from webhooks.integrations import get_all
        integrations = get_all()
        figma_cfg = integrations.get("figma", {}).get("default", {})
        key = figma_cfg.get("api_key", "") or figma_cfg.get("secret", "")
        if key:
            return key
    except Exception:
        pass
    return FIGMA_API_KEY


def parse_figma_url(url: str) -> dict:
    """
    Parse a Figma URL into file_key and optional node_id.

    Supports:
      - https://www.figma.com/file/FILEKEY/name
      - https://www.figma.com/design/FILEKEY/name
      - https://www.figma.com/file/FILEKEY/name?node-id=1-2
      - https://www.figma.com/proto/FILEKEY/...

    Returns:
        {"file_key": "...", "node_id": "..."} or empty dict if not a Figma URL.
    """
    patterns = [
        r"figma\.com/(?:file|design|proto)/([a-zA-Z0-9]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            file_key = match.group(1)
            # Extract node-id from query params
            node_id = ""
            node_match = re.search(r"node-id=([^&]+)", url)
            if node_match:
                node_id = node_match.group(1).replace("-", ":")
            return {"file_key": file_key, "node_id": node_id}
    return {}


def is_figma_url(text: str) -> bool:
    """Check if text contains a Figma URL."""
    return bool(re.search(r"figma\.com/(?:file|design|proto)/[a-zA-Z0-9]+", text))


def extract_figma_urls(text: str) -> list[str]:
    """Extract all Figma URLs from text."""
    return re.findall(r"https?://[^\s]*figma\.com/(?:file|design|proto)/[a-zA-Z0-9][^\s]*", text)


async def validate_token(api_key: str) -> dict:
    """Validate a Figma API token by fetching user info."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{FIGMA_API_BASE}/me",
                headers={"X-Figma-Token": api_key},
            )
        if resp.status_code == 200:
            user = resp.json()
            return {"ok": True, "message": f"Connected as {user.get('handle', user.get('email', 'user'))}"}
        if resp.status_code == 403:
            return {"ok": False, "error": "Invalid or expired token"}
        return {"ok": False, "error": f"Figma API returned HTTP {resp.status_code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


async def fetch_file_meta(file_key: str, api_key: str = "") -> dict:
    """Fetch file name and last modified date."""
    key = api_key or _get_api_key()
    if not key:
        return {"error": "No Figma API key configured"}

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{FIGMA_API_BASE}/files/{file_key}",
            headers={"X-Figma-Token": key},
            params={"depth": "1"},
        )
    if resp.status_code != 200:
        return {"error": f"Figma API error: {resp.status_code}"}

    data = resp.json()
    return {
        "name": data.get("name", ""),
        "last_modified": data.get("lastModified", ""),
        "version": data.get("version", ""),
    }


async def fetch_design(figma_url: str, api_key: str = "") -> dict:
    """
    Fetch design data from a Figma URL.

    Returns structured design context:
    - Component tree (frames, components, text nodes)
    - Styles (colors, fonts, spacing)
    - Layout info (auto-layout, constraints)

    Optimized for code generation — strips irrelevant metadata.
    """
    key = api_key or _get_api_key()
    if not key:
        return {"error": "No Figma API key configured. Add your token in Dashboard → Integrations → Figma."}

    parsed = parse_figma_url(figma_url)
    if not parsed:
        return {"error": f"Invalid Figma URL: {figma_url}"}

    file_key = parsed["file_key"]
    node_id = parsed.get("node_id", "")

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # Fetch file or specific node
            params = {}
            if node_id:
                params["ids"] = node_id
                params["depth"] = "4"
            else:
                params["depth"] = "3"

            resp = await client.get(
                f"{FIGMA_API_BASE}/files/{file_key}",
                headers={"X-Figma-Token": key},
                params=params,
            )

        if resp.status_code == 403:
            return {"error": "Figma token is invalid or doesn't have access to this file"}
        if resp.status_code == 404:
            return {"error": "Figma file not found"}
        if resp.status_code != 200:
            return {"error": f"Figma API error: HTTP {resp.status_code}"}

        data = resp.json()
        file_name = data.get("name", "")

        # Extract the target node(s)
        document = data.get("document", {})
        if node_id and "nodes" in data:
            # Node-specific response
            nodes = data["nodes"]
            target = nodes.get(node_id, {}).get("document", document)
        else:
            target = document

        # Simplify the design tree for code generation
        simplified = _simplify_node(target)

        # Extract global styles
        styles = _extract_styles(data.get("styles", {}))

        return {
            "file_name": file_name,
            "url": figma_url,
            "node_id": node_id or "(entire file)",
            "design": simplified,
            "styles": styles,
        }

    except httpx.TimeoutException:
        return {"error": "Figma API timeout — file may be too large. Try linking a specific frame (select it in Figma, then copy link)."}
    except Exception as e:
        return {"error": f"Failed to fetch Figma design: {str(e)[:200]}"}


async def fetch_render_image(file_key: str, node_id: str = "", api_key: str = "", scale: int = 2) -> dict:
    """Render the node (or the file's first canvas) to a PNG via Figma's image
    endpoint and return its URL. This is the VISUAL the `design_analysis` vision
    stage reads — the structured JSON from fetch_design() alone can't convey what
    the screen *looks like*, and a Figma link is fundamentally an image.

    Returns {"image_url": "<figma-cdn-url>"} or {"error": "..."}.
    """
    key = api_key or _get_api_key()
    if not key:
        return {"error": "No Figma API key configured."}
    if not file_key:
        return {"error": "Missing Figma file key."}
    params = {"format": "png", "scale": str(scale)}
    if node_id:
        params["ids"] = node_id
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{FIGMA_API_BASE}/images/{file_key}",
                headers={"X-Figma-Token": key},
                params=params,
            )
        if resp.status_code == 403:
            return {"error": "Figma token can't access this file (image render)."}
        if resp.status_code != 200:
            return {"error": f"Figma image API error: HTTP {resp.status_code}"}
        data = resp.json()
        if data.get("err"):
            return {"error": f"Figma image render error: {data['err']}"}
        images = data.get("images", {}) or {}
        url = images.get(node_id) if node_id else None
        if not url:
            url = next((v for v in images.values() if v), None)
        if not url:
            return {"error": "Figma returned no rendered image (node may be empty/offscreen)."}
        return {"image_url": url}
    except httpx.TimeoutException:
        return {"error": "Figma image render timeout."}
    except Exception as e:
        return {"error": f"Failed to render Figma image: {str(e)[:200]}"}


async def fetch_render_for_url(figma_url: str, api_key: str = "", scale: int = 2) -> dict:
    """Convenience: parse a Figma URL and return its rendered PNG url."""
    parsed = parse_figma_url(figma_url)
    if not parsed:
        return {"error": f"Invalid Figma URL: {figma_url}"}
    return await fetch_render_image(parsed["file_key"], parsed.get("node_id", ""), api_key, scale)


def _simplify_node(node: dict, depth: int = 0, max_depth: int = 5) -> dict:
    """
    Recursively simplify a Figma node tree.
    Strips internal IDs and metadata, keeps layout/style info relevant for code.
    """
    if depth > max_depth:
        return {"type": node.get("type", "?"), "name": node.get("name", "?"), "children": "...truncated"}

    result = {
        "type": node.get("type", "UNKNOWN"),
        "name": node.get("name", ""),
    }

    # Layout info
    if node.get("layoutMode"):
        result["layout"] = {
            "mode": node["layoutMode"],  # HORIZONTAL, VERTICAL
            "gap": node.get("itemSpacing", 0),
            "padding": {
                "top": node.get("paddingTop", 0),
                "right": node.get("paddingRight", 0),
                "bottom": node.get("paddingBottom", 0),
                "left": node.get("paddingLeft", 0),
            },
            "align": node.get("primaryAxisAlignItems", ""),
            "cross_align": node.get("counterAxisAlignItems", ""),
        }

    # Size
    bbox = node.get("absoluteBoundingBox", {})
    if bbox:
        result["size"] = {
            "width": round(bbox.get("width", 0)),
            "height": round(bbox.get("height", 0)),
        }

    # Text content
    if node.get("type") == "TEXT":
        result["text"] = node.get("characters", "")
        style = node.get("style", {})
        if style:
            result["font"] = {
                "family": style.get("fontFamily", ""),
                "size": style.get("fontSize", 0),
                "weight": style.get("fontWeight", 400),
                "align": style.get("textAlignHorizontal", ""),
            }

    # Colors (fills)
    fills = node.get("fills", [])
    if fills:
        solid_fills = [f for f in fills if f.get("type") == "SOLID" and f.get("visible", True)]
        if solid_fills:
            c = solid_fills[0].get("color", {})
            result["fill"] = _color_to_hex(c)

    # Stroke
    strokes = node.get("strokes", [])
    if strokes:
        result["stroke"] = {
            "color": _color_to_hex(strokes[0].get("color", {})) if strokes[0].get("color") else "",
            "weight": node.get("strokeWeight", 1),
        }

    # Corner radius
    if node.get("cornerRadius"):
        result["borderRadius"] = node["cornerRadius"]

    # Effects (shadows, blurs)
    effects = [e for e in node.get("effects", []) if e.get("visible", True)]
    if effects:
        result["effects"] = [
            {"type": e["type"], "radius": e.get("radius", 0)}
            for e in effects[:3]
        ]

    # Children
    children = node.get("children", [])
    if children:
        result["children"] = [
            _simplify_node(child, depth + 1, max_depth)
            for child in children
        ]

    return result


def _color_to_hex(color: dict) -> str:
    """Convert Figma RGBA (0-1 floats) to hex."""
    if not color:
        return ""
    r = round(color.get("r", 0) * 255)
    g = round(color.get("g", 0) * 255)
    b = round(color.get("b", 0) * 255)
    a = color.get("a", 1)
    if a < 1:
        return f"rgba({r}, {g}, {b}, {a:.2f})"
    return f"#{r:02x}{g:02x}{b:02x}"


def _extract_styles(styles: dict) -> dict:
    """Extract global style definitions."""
    if not styles:
        return {}
    result = {}
    for style_id, style in styles.items():
        name = style.get("name", style_id)
        stype = style.get("styleType", "")
        result[name] = {"type": stype}
    return result


def format_design_context(design_data: dict) -> str:
    """
    Format fetched design data into a text block for injection into analysis prompt.
    """
    if "error" in design_data:
        return f"## Figma Design\n\n(Failed to load: {design_data['error']})"

    file_name = design_data.get("file_name", "")
    url = design_data.get("url", "")
    design = design_data.get("design", {})
    styles = design_data.get("styles", {})

    lines = [
        f"## Figma Design: {file_name}",
        f"URL: {url}",
        "",
        "### Component Tree",
        "",
        json.dumps(design, indent=2, ensure_ascii=False)[:8000],
    ]

    if styles:
        lines += [
            "",
            "### Global Styles",
            "",
            json.dumps(styles, indent=2, ensure_ascii=False)[:2000],
        ]

    lines += [
        "",
        "### Instructions",
        "Use the component tree above to generate code that matches this design.",
        "Pay attention to: layout mode (flex direction), spacing (gap/padding),",
        "colors (fill/stroke), font sizes, border radius, and component hierarchy.",
    ]

    return "\n".join(lines)
