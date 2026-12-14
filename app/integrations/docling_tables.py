"""Read native Docling grids and reconcile page breaks with PDF text-line geometry."""

import hashlib

from app.integrations.protocols import DocumentNode


def excel_range(box, row=None):
    from openpyxl.utils import get_column_letter

    top = int(box.t) + 1 + (row or 0)
    bottom = top if row is not None else int(box.b)
    return f"{get_column_letter(int(box.l) + 1)}{top}:{get_column_letter(int(box.r))}{bottom}"


def _region(page, boxes, lines):
    # Retain verbatim text lines separately from synthesized row text and separators.
    pieces = []
    for line, b in sorted(lines, key=lambda pair: (pair[1].t, pair[1].l)):
        if line.strip() and any(
            c.l - 1 <= b.l and b.r <= c.r + 1 and c.t - 1 <= b.t and b.b <= c.b + 1 for c in boxes
        ):
            pieces.append(
                {
                    "text": line,
                    "bbox": _box([b]),
                    "sha256": hashlib.sha256(line.encode()).hexdigest(),
                }
            )
    return {"page": page, "bbox": _box(boxes), "lines": pieces}


def _box(boxes):
    return [
        min(b.l for b in boxes),
        min(b.t for b in boxes),
        max(b.r for b in boxes),
        max(b.b for b in boxes),
    ]


def _row(location, values):
    text = " | ".join(values)
    return DocumentNode(
        text=text,
        node_type="table",
        location={
            **location,
            "row_values": values,
            "quote_hash": hashlib.sha256(text.encode()).hexdigest(),
        },
    )


def _prefix(row, values, lines):
    # TableFormer can attach an unnumbered continuation to the next numbered row.
    # Split only on actual PDF lines above the next row's body, never by string length.
    body = [c.bbox for c in row[2:-1] if c.bbox and c.row_span == 1]
    if not body or not lines:
        return [], []
    top = min(b.t for b in body)
    prefix = [""] * len(row)
    boxes = []
    for i, cell in enumerate(row):
        b = cell.bbox
        if not b or b.t >= top - 2 or cell.row_span != 1:
            continue
        for line, box in sorted(lines, key=lambda pair: pair[1].t):
            if b.t - 1 <= box.t and box.b < top and b.l - 1 <= box.l and box.r <= b.r + 1:
                line = line.strip()
                if line and values[i].startswith(line):
                    prefix[i] += line
                    boxes.append(box)
                    values[i] = values[i][len(line) :].strip()
    return prefix, boxes


def append_rows(nodes, table, location, table_no, lines=()):
    grid = table.data.grid
    page = location.get("page")
    headers = []
    for index, row in enumerate(grid):
        values = [cell.text.strip() for cell in row]
        if not any(values):
            continue
        if index == len(headers) and (
            all(c.column_header for c in row)
            or (not index and values[0] in {"序号", "编号", "No.", "序"})
        ):
            headers.append(values)
            continue
        serial = int(values[0]) if values[0].isdecimal() else None
        boxes = [c.bbox for c in row if c.bbox and c.row_span == 1]
        previous = nodes[-1].location if nodes else {}
        if (
            headers
            and index == len(headers)
            and page
            and previous.get("pages")
            and previous["pages"][-1] + 1 == page
            and previous.get("serial")
            and "".join(str(headers).split()) == "".join(str(previous.get("headers")).split())
        ):
            prefix, extra = [], []
            if not values[0] and not any(values[2:-1]):
                prefix, extra = values, boxes
            elif serial == previous["serial"] + 1:
                prefix, extra = _prefix(row, values, lines)
            if extra and any(prefix):
                joined = [a + b for a, b in zip(previous["row_values"], prefix, strict=True)]
                nodes[-1] = _row(
                    {
                        **previous,
                        "pages": [*previous["pages"], page],
                        "regions": [*previous["regions"], _region(page, extra, lines)],
                    },
                    joined,
                )
                if prefix is values:
                    continue
                boxes = [
                    b
                    for _, b in lines
                    if b.t >= max(e.b for e in extra)
                    and any(
                        c.l - 1 <= b.l and b.r <= c.r + 1 and c.t - 1 <= b.t and b.b <= c.b + 1
                        for c in boxes
                    )
                ] or boxes
        loc = {
            **location,
            "content_kind": "table_row",
            "table_index": table_no,
            "headers": headers,
            "table_row": serial or index + 1,
            "serial": serial,
            "pages": [page] if page else [],
            "regions": [],
        }
        if boxes:
            box = _box(boxes)
            loc.update(
                bbox=box,
                bounding_box=box,
                coord_origin="TOPLEFT",
                regions=[_region(page, boxes, lines)],
            )
        if loc["kind"] == "xlsx_cell" and table.prov:
            loc["cell_range"] = excel_range(table.prov[0].bbox, index)
        nodes.append(_row(loc, values))
