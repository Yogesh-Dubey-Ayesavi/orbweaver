"""Orbweaver: say what you want and where to look, get clean records back.

    from orbweaver import Orbweaver
    orb = Orbweaver("recipes/student-offers.yaml")
    print(orb.preview())          # reads one source and shows what it finds; saves nothing
    orb.run()                     # learns the sources, then collects from them
    for offer in orb.records():
        print(offer["name"], offer["url"])
"""
from brabble.engine.proxy import ProxyError

from .core import Orbweaver
from .recipe import RecipeError

__all__ = ["Orbweaver", "ProxyError", "RecipeError"]
