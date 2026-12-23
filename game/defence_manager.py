"""Whether a village is under attack.

What is done about it lives elsewhere: game/dodge.py, game/snipe.py,
game/csnipe.py. (Sending a fixed share of the defence to an attacked village,
from the original bot, was removed: it never got to another village.)
"""
import logging

from core.extractors import Extractor


class DefenceManager:
    wrapper = None
    village_id = None
    under_attack = False
    logger = None

    def __init__(self, village_id=None, wrapper=None):
        self.village_id = village_id
        self.wrapper = wrapper
        self.logger = logging.getLogger("Defence Manager")

    @staticmethod
    def detect_incoming(main):
        """
        Detect whether the village is under attack.

        Primary signal: the account-wide incoming-attack count exposed in the
        page's game data (player.incomings). This is robust against asset
        renames (e.g. command/attack.png -> .webp). For single-village accounts
        this maps directly to "this village is under attack".

        Fallback: the legacy command/attack icon string, in case the game data
        is unavailable for some reason.
        """
        game_data = Extractor.game_state(main)
        if game_data:
            incomings = game_data.get("player", {}).get("incomings")
            if incomings is not None:
                try:
                    return int(incomings) > 0
                except (TypeError, ValueError):
                    pass
        return "command/attack.png" in main or "command/attack.webp" in main

    def update(self, main):
        """Read off a village page whether it is under attack."""
        self.under_attack = self.detect_incoming(main)
