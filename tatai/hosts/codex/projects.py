"""Codex App projects: finding or creating the project whose root is a folder."""
from pathlib import Path
import uuid

from app_server_bridge import query_app_server


def codex_project_for(folder):
    """The Codex project whose root is this folder, created when there is none yet."""
    cursor = None
    for _ in range(20):
        params = {'limit': 100, **({'cursor': cursor} if cursor else {})}
        result = query_app_server([('project/list', params)], experimental=True)[0]
        if 'error' in result:
            raise RuntimeError(result['error'])
        for item in result.get('data', []):
            if any(isinstance(root, dict) and root.get('path') == folder for root in item.get('roots') or []):
                return item['id']
        cursor = result.get('nextCursor')
        if not cursor:
            break
    created = query_app_server([('project/create', {'name': Path(folder).name, 'roots': [{'path': folder}],
                                                     'idempotencyKey': str(uuid.uuid4())})],
                               experimental=True)[0]
    if 'error' in created:
        raise RuntimeError(created['error'])
    project = created.get('project') or created
    if not isinstance(project.get('id'), str):
        raise RuntimeError('Codex 未返回项目 ID')
    return project['id']
