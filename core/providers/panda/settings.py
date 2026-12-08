import typing

from core.base.config_models import PandaProviderConfig
from core.base.types import DownloadProviderSettings, _ProviderField


class OwnSettings(DownloadProviderSettings):
    config_model_class = PandaProviderConfig
    config_model: PandaProviderConfig

    hath_dl_folder = _ProviderField[str]("locations")
    local_hath_folder = _ProviderField[str]("locations")
    remote_hath_dir = _ProviderField[str]("locations")
    accepted_rss_categories = _ProviderField[list[typing.Any]]("general")
    use_ex_for_fjord = _ProviderField[bool]("general")
    auto_process_newer = _ProviderField[bool]("general")
    auto_process_first = _ProviderField[bool]("general")
    auto_process_parent = _ProviderField[bool]("general")
    mark_relationships = _ProviderField[bool]("general")
    confirm_files_after_download = _ProviderField[bool]("general")
    api_concurrent_limit = _ProviderField[int]("api", "concurrent_limit")
    api_wait_limit = _ProviderField[float]("api", "wait_limit")
    # Maximum cost for hath and archive downloads; None disables, 0 = only free.
    maximum_gp_cost_for_dls = _ProviderField[float | None]("general")
    # Maximum GP/MB cost for hath and archive downloads; None disables, 0 = only free.
    maximum_gp_mb_ratio_for_dls = _ProviderField[float | None]("general")
    proceed_with_download_if_lowest_cost = _ProviderField[bool]("general")
