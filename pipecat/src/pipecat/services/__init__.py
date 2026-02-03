# pipecat/services/__init__.py

class DeprecatedModuleProxy:
    """
    Backward-compatibility shim for Dograh.
    Azure imports expect this symbol.
    """
    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        raise AttributeError(
            f"DeprecatedModuleProxy: attribute '{name}' is deprecated"
        )
