"""Read a clip's supplied product record without inferring identity from an action."""
import json
from pathlib import Path


def read_source(video):
    sidecar = video.with_name(video.name + '.source.json')
    if not sidecar.exists() and video.name == 'original.mp4':
        sidecar = video.parent / 'source.json'
    try:
        record = json.loads(sidecar.read_text())
        item = record.get('item')
        if not isinstance(item, str) or not item.strip():
            return None
        specs = record.get('spec', [])
        color = next((s.get('value') for s in specs if isinstance(s, dict)
                      and s.get('name') in ('カラー', '颜色', 'color')), None)
        return {'item': item, 'color': color, 'review': record.get('review'),
                'source': record.get('url'), 'sidecar': str(sidecar)}
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def assess_batch(assets, item, color):
    rows = []
    for key, path in assets.items():
        source = read_source(path)
        status = 'unknown'
        if source and item:
            if source['item'] != item or (color and source['color'] and color != source['color']):
                status = 'other'
            elif not color or color == source['color']:
                status = 'source_match'
        elif source:
            status = 'source_recorded'
        rows.append({'asset':key,'file':path.name,'source_evidence':source,'product_status':status})
    return rows
