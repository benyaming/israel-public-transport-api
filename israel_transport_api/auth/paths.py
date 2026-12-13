def normalize_root_path(root_path: str) -> str:
    """'' for no prefix, otherwise '/prefix' (collapses '//' produced by ROOT_PATH='/')."""
    stripped = (root_path or '').strip('/')
    return f'/{stripped}' if stripped else ''


def route_path(scope) -> str:
    """The request path with the deployment root_path prefix removed.

    Works whether or not the reverse proxy already stripped the prefix.
    """
    path = scope.get('path', '') or '/'
    root = normalize_root_path(scope.get('root_path', ''))
    if root and (path == root or path.startswith(root + '/')):
        path = path[len(root):] or '/'
    return path
