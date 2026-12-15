from loguru import logger

from framework_common.utils.random_str import random_str
from run.ai_generated_art.service.aiDraw import SdDraw0
from run.ai_generated_art.service.config_helper import get_ai_draw_config, get_sd_urls
from run.ai_generated_art.service.wildcard import replace_wildcards


async def simple_call_text2img1( config, tag):

    if get_ai_draw_config(config).get("sd画图", False) and get_sd_urls(config):
        global turn

        tag, log = await replace_wildcards(tag)

        path = f"data/pictures/cache/{random_str()}.png"
        logger.info(f"开始调用sd api。{tag}")
        try:

            args = {}

            p = await SdDraw0(tag, path, config, 114514, args)

            return p

        except Exception as e:
            logger.error(e)
            logger.error(f"sd api调用失败。{e}")
