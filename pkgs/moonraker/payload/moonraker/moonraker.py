# The entry point the moonraker service runs.
#
# The package is the moonraker/ directory beside this file, which is what makes
# this directory, and not $MODDIR, the source directory Moonraker reserves.
# Python puts a script's own directory first on sys.path, and there a package
# wins over a module of the same name, so the import below finds the package.
if __name__ == "__main__":
    import importlib

    importlib.import_module(".server", "moonraker").main(False)
