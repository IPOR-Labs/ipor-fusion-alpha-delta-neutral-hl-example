import time

import schedule

from delta_neutral_alpha.alpha_bot import AlphaBot
from delta_neutral_alpha.logging_config import get_logger


class Scheduler:
    def __init__(self, fusion_alpha_bot: AlphaBot, interval: int):
        self.fusion_alpha_bot = fusion_alpha_bot
        self.interval = interval
        self.logger = get_logger("Scheduler")

    def schedule(self):
        self.logger.info("scheduler started", interval_s=self.interval)

        # The first pass now, not one interval from now. Before the job is
        # registered: `schedule` counts the interval from then, and from the
        # end of each later run, so every gap is a full interval.
        self.fusion_alpha_bot.do_fusion()

        schedule.every(self.interval).seconds.do(self.fusion_alpha_bot.do_fusion)

        while True:
            schedule.run_pending()
            time.sleep(1)
