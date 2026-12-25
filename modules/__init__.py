try:
    import modules.private as local_extensions
except ModuleNotFoundError as error:
    if error.name != "modules.private":
        raise
    local_extensions = None
