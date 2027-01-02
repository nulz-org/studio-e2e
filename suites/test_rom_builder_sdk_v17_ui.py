"""SDK 1.7.0 contract and out-of-process GUI E2E suite for Custom ROM Builder."""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.plugins.nulz_e2e_rom_builder.nulz_e2e_rom_builder.images import (
    V17_CALVAR_ROM_ID,
    V17_FALLBACK_ROM_ID,
    V17_ROM_ID,
    V17_SUPER_ROM_ID,
    build_v17_calvar_rom,
    build_v17_fallback_rom,
    build_v17_stock_rom,
    build_v17_superseded_rom,
    compute_sum16_be,
    parse_patch_header,
    read_stored_checksum,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e]

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_RB_PLUGIN_ID = "nulz.e2e.rom_builder"


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_modals(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _run_studio_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    args: list[str] | None = None,
    *,
    timeout: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    env["QT_QPA_PLATFORM"] = "offscreen"
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    py_entries = [str(sdk_src)] if sdk_src.is_dir() else []
    py_entries.extend([str(studio_dir), str(REPO_ROOT), *parts])
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    proc = subprocess.run(
        [str(studio_python), "-c", script, *(args or [])],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _open_rom_builder_from_menu(client: BridgeClient) -> None:
    client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.rom_builder")


def _browse_file_in_builder(
    client: BridgeClient,
    btn_ui_id: str,
    file_path: Path,
) -> None:
    client.click({"ui_id": btn_ui_id}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=file_path, accept=True)
    client.wait_for_modal(ui_id="dialog.rom_builder")


def _wait_widget_visible(
    client: BridgeClient,
    ui_id: str,
    *,
    visible: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("visible")) is visible

    _wait_until(_check, timeout=timeout, description=f"{ui_id} visible={visible}")
    return last


def _wait_widget_enabled(
    client: BridgeClient,
    ui_id: str,
    *,
    enabled: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("enabled")) is enabled

    _wait_until(_check, timeout=timeout, description=f"{ui_id} enabled={enabled}")
    return last


def _wait_widget_text(
    client: BridgeClient,
    ui_id: str,
    expected_substring: str,
    *,
    exact: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        txt = str(last.get("text", ""))
        return (txt == expected_substring) if exact else (expected_substring in txt)

    _wait_until(
        _check,
        timeout=timeout,
        description=f"{ui_id} text {'==' if exact else 'contains'} {expected_substring!r}",
    )
    return last


def _wait_checkbox_state(
    client: BridgeClient,
    ui_id: str,
    *,
    checked: bool,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("checked")) is checked

    _wait_until(_check, timeout=timeout, description=f"{ui_id} checked={checked}")
    return last


def _wait_widget_value(
    client: BridgeClient,
    ui_id: str,
    expected_value: int,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("value") == expected_value)

    _wait_until(_check, timeout=timeout, description=f"{ui_id} value=={expected_value!r}")
    return last


def _spinbox_lineedit_text(client: BridgeClient, spinbox_ui_id: str) -> str:
    edit_info = client.get_widget_info(
        {
            "class_name": "QLineEdit",
            "within": {"ui_id": spinbox_ui_id, "visible_only": False},
            "visible_only": False,
        }
    )
    return str(edit_info.get("text", ""))


_CONTRACT_PROBE_SCRIPT = r"""
import json
import operator
import sys
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace

import nulz.plugins.api as host_api
import nulz_studio_sdk as sdk
import nulz_studio_sdk.api as sdk_api
import nulz_studio_sdk.rom as sdk_rom
import nulz_studio_sdk.rom_builder as rb
from nulz.rom.models import RomDefinition, RomDefinitionPack, RomIdDef
from nulz.rom.overlays import _ResolveCtx, _run_image_resolvers
from nulz_studio_sdk import (
    CAPABILITY_MIN_API_VERSIONS,
    PLUGIN_API_VERSION,
    RomBuilderFeatureOptionChoice,
    RomBuilderFeatureOptionSpec,
    RomBuilderInspection,
    RomBuilderPlan,
    RomFactoryConfigFlag,
    RomIdDefProtocol,
    RomIdMetadataProtocol,
    RomImageResolution,
    RomImageResolverRegistry,
    RomSupersession,
    RomVehicleMetadata,
    is_api_compatible,
)
from nulz_studio_sdk.api import SDK_VERSION


def _expect_raises(exc_type, fn):
    try:
        fn()
    except exc_type:
        return
    raise AssertionError(f"Expected {exc_type.__name__} to be raised")


# 1. SDK version, API version, capability floor, and public re-exports.
assert SDK_VERSION == "1.7.0", SDK_VERSION
assert sdk.__version__ == "1.7.0", sdk.__version__
assert PLUGIN_API_VERSION == "1.7", PLUGIN_API_VERSION
assert CAPABILITY_MIN_API_VERSIONS["rom_builder"] == "1.6"
assert is_api_compatible("1.6", PLUGIN_API_VERSION) is True
assert is_api_compatible("1.7", PLUGIN_API_VERSION) is True

for mod in (sdk, sdk_api, sdk_rom, rb, host_api):
    for sym in (
        "RomVehicleMetadata",
        "RomFactoryConfigFlag",
        "RomBuilderIntDisplayFormat",
        "VALID_ROM_BUILDER_INT_DISPLAY_FORMATS",
    ):
        assert sym in mod.__all__, (mod.__name__, sym)
        assert getattr(mod, sym) is getattr(rb, sym), (mod.__name__, sym)

for mod in (sdk, sdk_api, sdk_rom, host_api):
    assert "RomIdMetadataProtocol" in mod.__all__, mod.__name__
    assert mod.RomIdMetadataProtocol is RomIdMetadataProtocol


@dataclass(frozen=True)
class _LegacyRomId:
    xmlid: str
    internal_id_address: int = 0
    internal_id_string: str = ""
    file_size: int = 1024
    checksum_module: str = ""


@dataclass(frozen=True)
class _RichRomId:
    xmlid: str
    internal_id_address: int = 0
    internal_id_string: str = ""
    file_size: int = 1024
    checksum_module: str = ""
    ecu_id: str = ""
    case_id: str = ""
    make: str = ""
    model: str = ""
    submodel: str = ""
    trim: str = ""
    family: str = ""
    market: str = ""
    year: str = ""
    engine: str = ""
    transmission: str = ""
    transmission_gears: str = ""
    drivetrain: str = ""
    cruise: str = ""
    memmodel: str = ""
    factory_options: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))


legacy_rid = _LegacyRomId(xmlid="OLD16")
assert isinstance(legacy_rid, RomIdDefProtocol)
assert not isinstance(legacy_rid, RomIdMetadataProtocol)
rich_rid = _RichRomId(xmlid="NEW17", make="Nulz", model="Apex", memmodel="MCU59")
assert isinstance(rich_rid, RomIdDefProtocol)
assert isinstance(rich_rid, RomIdMetadataProtocol)

# 2. RomVehicleMetadata: is_empty, from_rom_id (full + family_only), with_fallback, deep freeze.
assert RomVehicleMetadata().is_empty is True
raw_details = {"tags": ["a", "b"]}
vm = RomVehicleMetadata(
    make=" Nulz ",
    model=" Apex ",
    mcu=" MCU59 ",
    details=raw_details,
)
raw_details["tags"].append("c")
assert vm.is_empty is False
assert vm.make == "Nulz"
assert vm.model == "Apex"
assert vm.mcu == "MCU59"
assert isinstance(vm.details, MappingProxyType)
assert vm.details["tags"] == ("a", "b")
_expect_raises(TypeError, lambda: operator.setitem(vm.details, "x", 1))

assert RomVehicleMetadata.from_rom_id(None) is None
assert RomVehicleMetadata.from_rom_id(SimpleNamespace(xmlid="EMPTY")) is None

duck = SimpleNamespace(
    make="Nulz",
    model="Tourer",
    submodel="Sport",
    trim="GT",
    years="2011-2013",
    market="JDM",
    family="Nulz V6",
    engine="3.7L V6",
    transmission="AT",
    transmission_gears="7AT",
    drivetrain="4WD",
    memmodel="MCU59",
    case_id="CASE1",
    ecu_id="ECU1",
)
from_full = RomVehicleMetadata.from_rom_id(duck)
assert from_full is not None
assert from_full.year == "2011-2013"
assert from_full.transmission == "7AT"
assert from_full.mcu == "MCU59"
assert from_full.drivetrain == "4WD"
assert from_full.engine == "3.7L V6"

from_fam = RomVehicleMetadata.from_rom_id(duck, family_only=True)
assert from_fam is not None
assert (from_fam.family, from_fam.mcu) == ("Nulz V6", "MCU59")
assert (
    from_fam.make,
    from_fam.model,
    from_fam.submodel,
    from_fam.trim,
    from_fam.year,
    from_fam.market,
    from_fam.engine,
    from_fam.transmission,
    from_fam.drivetrain,
) == ("", "", "", "", "", "", "", "", "")

merged = RomVehicleMetadata(make="Primary", details={"k": 1}).with_fallback(
    RomVehicleMetadata(make="Fallback", model="Coupe", mcu="MCU58", details={"k": 2, "x": 9})
)
assert (merged.make, merged.model, merged.mcu) == ("Primary", "Coupe", "MCU58")
assert merged.details["k"] == 1 and merged.details["x"] == 9

# 3. RomFactoryConfigFlag: display_text variants + case-insensitive duplicate key rejection.
assert RomFactoryConfigFlag("vdc", "VDC", "Enabled", enabled=True).display_text == "VDC"
assert RomFactoryConfigFlag("vdc", "VDC", "Yes", enabled=True).display_text == "VDC"
assert RomFactoryConfigFlag("vdc", "VDC", "VDC", enabled=True).display_text == "VDC"
assert RomFactoryConfigFlag("vdc", "VDC", "Disabled", enabled=False).display_text == "VDC: Disabled"
assert (
    RomFactoryConfigFlag("knock", "Knock Sensor", "Dual-bank").display_text
    == "Knock Sensor: Dual-bank"
)
assert (
    RomFactoryConfigFlag(
        "cruise", "Cruise Control", "Radar", enabled=True, summary="Adaptive Cruise"
    ).display_text
    == "Adaptive Cruise"
)

f_a = RomFactoryConfigFlag("cruise", "Cruise", "Standard")
f_dup = RomFactoryConfigFlag("Cruise", "Cruise", "Adaptive")
_expect_raises(
    ValueError,
    lambda: RomBuilderInspection("e2e.rb", True, factory_config=(f_a, f_dup)),
)
_expect_raises(
    ValueError,
    lambda: RomBuilderInspection("e2e.rb", True, target_factory_config=(f_a, f_dup)),
)

# 4. RomIdDef.from_dict: year/years str|int ok, bool/list rejected, frozen factory_options.
rid_str = RomIdDef.from_dict(
    {
        "xmlid": "R1",
        "internal_id_address": 0,
        "file_size": 1024,
        "year": "2011-2013",
        "engine": "3.7L V6",
        "trim": "Touring",
        "family": "Nulz V6",
        "drivetrain": "4WD",
        "transmission_gears": "7AT",
        "cruise": "Adaptive",
        "factory_options": {"vdc": True, "bits": [1, 2]},
    }
)
assert rid_str.year == "2011-2013"
assert rid_str.engine == "3.7L V6"
assert rid_str.transmission_gears == "7AT"
assert isinstance(rid_str.factory_options, MappingProxyType)
assert rid_str.factory_options["bits"] == (1, 2)

rid_int_year = RomIdDef.from_dict(
    {"xmlid": "R2", "internal_id_address": 0, "file_size": 1024, "year": 2012}
)
assert rid_int_year.year == "2012"

rid_years_int = RomIdDef.from_dict(
    {"xmlid": "R3", "internal_id_address": 0, "file_size": 1024, "years": 2014}
)
assert rid_years_int.year == "2014"

rid_years_str = RomIdDef.from_dict(
    {"xmlid": "R4", "internal_id_address": 0, "file_size": 1024, "years": "2010-2012"}
)
assert rid_years_str.year == "2010-2012"

for bad_year in (True, False, [2012], {"y": 2012}):
    _expect_raises(
        ValueError,
        lambda val=bad_year: RomIdDef.from_dict(
            {"xmlid": "BAD", "internal_id_address": 0, "file_size": 1024, "year": val}
        ),
    )
    _expect_raises(
        ValueError,
        lambda val=bad_year: RomIdDef.from_dict(
            {"xmlid": "BAD", "internal_id_address": 0, "file_size": 1024, "years": val}
        ),
    )

# 5. RomBuilderInspection.resolved_vehicle() & resolved_target_vehicle().
donor_def = RomDefinition(
    RomIdDef(
        xmlid="DONOR01",
        internal_id_address=0,
        internal_id_string="DONOR01",
        file_size=1024,
        make="DonorMake",
        model="DonorModel",
        family="Shared Family",
        engine="3.8L Donor",
        drivetrain="RWD",
        memmodel="MCU58",
        case_id="CASE-D",
        ecu_id="ECU-D",
    ),
    None,
    (),
)
# 5a. calibration_variant -> family_only=True
insp_cv = RomBuilderInspection(
    "e2e.rb",
    True,
    rom_id="CALVAR01",
    resolution=RomImageResolution(
        match_kind="calibration_variant",
        base_definition=donor_def,
        base_xmlid="DONOR01",
    ),
)
rv_cv = insp_cv.resolved_vehicle()
assert rv_cv is not None
assert (rv_cv.family, rv_cv.mcu) == ("Shared Family", "MCU58")
assert (rv_cv.make, rv_cv.model, rv_cv.engine, rv_cv.drivetrain) == ("", "", "", "")

# 5b. rom_ids_compatible fail-closed mismatch on known_stock
insp_mismatch = RomBuilderInspection(
    "e2e.rb",
    True,
    rom_id="OTHER_ROM_99",
    resolution=RomImageResolution(
        match_kind="known_stock",
        base_definition=donor_def,
        base_xmlid="DONOR01",
    ),
)
assert insp_mismatch.resolved_vehicle() is None

# 5c. Plugin vehicle with identity merges ONLY hardware IDs (mcu/case_id/ecu_id)
insp_hw_only = RomBuilderInspection(
    "e2e.rb",
    True,
    rom_id="DONOR01",
    resolution=RomImageResolution(
        match_kind="known_stock",
        base_definition=donor_def,
        base_xmlid="DONOR01",
    ),
    vehicle=RomVehicleMetadata(make="PluginMake", model="PluginModel"),
)
rv_hw = insp_hw_only.resolved_vehicle()
assert rv_hw is not None
assert (rv_hw.make, rv_hw.model, rv_hw.mcu, rv_hw.case_id, rv_hw.ecu_id) == (
    "PluginMake",
    "PluginModel",
    "MCU58",
    "CASE-D",
    "ECU-D",
)
assert (rv_hw.engine, rv_hw.drivetrain) == ("", "")

# 5d. supersession.mcu fallback on source and target (and target matching)
sup = RomSupersession(source="SRC_SUP", target="DONOR01", kind="factory-update", mcu="MCU_SUP")
insp_sup = RomBuilderInspection(
    "e2e.rb",
    True,
    rom_id="SRC_SUP",
    resolution=RomImageResolution(
        match_kind="superseded",
        base_definition=donor_def,
        base_xmlid="DONOR01",
    ),
    supersession=sup,
    vehicle=RomVehicleMetadata(make="SrcMake", model="SrcModel"),
    target_vehicle=RomVehicleMetadata(make="TgtMake", model="TgtModel"),
)
rv_src = insp_sup.resolved_vehicle()
rv_tgt = insp_sup.resolved_target_vehicle()
assert rv_src is not None and rv_src.mcu == "MCU_SUP"
assert rv_tgt is not None and rv_tgt.mcu == "MCU58" and rv_tgt.engine == ""

insp_sup_tgt_mcu = RomBuilderInspection(
    "e2e.rb",
    True,
    rom_id="SRC_SUP",
    supersession=sup,
    target_vehicle=RomVehicleMetadata(make="TgtMake", model="TgtModel"),
)
rv_tgt_sup = insp_sup_tgt_mcu.resolved_target_vehicle()
assert rv_tgt_sup is not None and rv_tgt_sup.mcu == "MCU_SUP"

# 6. RomBuilderFeatureOptionSpec fail-closed validation.
auto_opt = RomBuilderFeatureOptionSpec(
    option_id="lt_pool_size",
    label="RAM Pool Size",
    kind="int",
    default=None,
    min_value=256,
    max_value=4096,
    step=64,
    unit="B",
    auto_label="  Auto (Maximum Fit)  ",
)
assert auto_opt.supports_auto is True
assert auto_opt.auto_label == "Auto (Maximum Fit)"

blank_auto = RomBuilderFeatureOptionSpec(
    option_id="n", label="N", kind="int", default=4, auto_label="   "
)
assert blank_auto.supports_auto is False and blank_auto.auto_label == ""

_expect_raises(
    ValueError,
    lambda: RomBuilderFeatureOptionSpec(
        option_id="bad_auto_def",
        label="Bad",
        kind="int",
        default=512,
        auto_label="Auto",
    ),
)
_expect_raises(
    ValueError,
    lambda: RomBuilderFeatureOptionSpec(
        option_id="bad_auto_kind",
        label="Bad",
        kind="bool",
        default=None,
        auto_label="Auto",
    ),
)
_expect_raises(
    ValueError,
    lambda: RomBuilderFeatureOptionSpec(
        option_id="bad_auto_choice",
        label="Bad",
        kind="choice",
        default=None,
        choices=(RomBuilderFeatureOptionChoice("a", "A"),),
        auto_label="Auto",
    ),
)

hex_opt = RomBuilderFeatureOptionSpec(
    option_id="base_can_id",
    label="Base CAN ID",
    kind="int",
    default=0x6F0,
    min_value=0x001,
    max_value=0x6F0,
    step=1,
    display_format="hex",
    advanced=True,
)
assert hex_opt.display_format == "hex" and hex_opt.advanced is True
assert hex_opt.supports_auto is False

for bad_fmt in ("HEX", "octal", "", 16, None):
    _expect_raises(
        ValueError,
        lambda fmt=bad_fmt: RomBuilderFeatureOptionSpec(
            option_id="bad_fmt", label="Bad", kind="int", display_format=fmt
        ),
    )
_expect_raises(
    ValueError,
    lambda: RomBuilderFeatureOptionSpec(
        option_id="bad_hex_kind", label="Bad", kind="float", display_format="hex"
    ),
)
for bad_hex_kw in ({"min_value": -1}, {"max_value": -1}, {"default": -1}):
    _expect_raises(
        ValueError,
        lambda kw=bad_hex_kw: RomBuilderFeatureOptionSpec(
            option_id="neg_hex", label="Bad", kind="int", display_format="hex", **kw
        ),
    )
for bad_adv in (1, 0, "true", None):
    _expect_raises(
        ValueError,
        lambda adv=bad_adv: RomBuilderFeatureOptionSpec(
            option_id="bad_adv", label="Bad", kind="bool", advanced=adv
        ),
    )

# 7. RomBuilderPlan.effective_feature_options deep freeze & effective_option_value().
raw_eff = {
    " live_tuning ": {
        " lt_pool_size ": 3584,
        "zero_opt": 0,
        "false_opt": False,
        "none_opt": None,
        "nested": {"spans": [64, 128], "buf": bytearray(b"\xaa\xbb")},
    }
}
plan = RomBuilderPlan(
    provider_id="e2e.rb",
    valid=True,
    effective_features=("live_tuning",),
    effective_feature_options=raw_eff,
)
raw_eff[" live_tuning "][" lt_pool_size "] = 9999
raw_eff[" live_tuning "]["nested"]["spans"].append(256)
raw_eff[" live_tuning "]["nested"]["buf"][0] = 0x00

assert isinstance(plan.effective_feature_options, MappingProxyType)
assert isinstance(plan.effective_feature_options["live_tuning"], MappingProxyType)
assert plan.effective_option_value("live_tuning", "lt_pool_size") == 3584
assert plan.effective_option_value(" live_tuning ", " lt_pool_size ") == 3584
assert plan.effective_option_value("live_tuning", "zero_opt", default=99) == 0
assert plan.effective_option_value("live_tuning", "false_opt", default=True) is False
assert plan.effective_option_value("live_tuning", "none_opt", default=256) == 256
assert plan.effective_option_value("live_tuning", "missing", default=123) == 123
assert plan.effective_feature_options["live_tuning"]["nested"]["spans"] == (64, 128)
assert plan.effective_feature_options["live_tuning"]["nested"]["buf"] == b"\xaa\xbb"
_expect_raises(TypeError, lambda: operator.setitem(plan.effective_feature_options, "x", {}))

# 8. _run_image_resolvers() materializes base_definition & base_xmlid on RomImageResolution.
pack_def = RomDefinition(
    RomIdDef(
        xmlid="PACK_ROM_01",
        internal_id_address=0,
        internal_id_string="PACK_ROM_01",
        file_size=64,
        make="Nulz",
        model="ResolverTest",
        memmodel="MCU59",
    ),
    None,
    (),
)
pack = RomDefinitionPack(schema_version=1, source_path=None, roms=(pack_def,))


class _XmlidOnlyResolver:
    resolver_id = "e2e.v17.xmlid_only"
    display_name = "XMLID Only Resolver"
    priority = 10

    def resolve_image(self, image, /, *, base_definition=None, pack=None):
        del image, base_definition, pack
        return RomImageResolution(
            match_kind="known_stock",
            code_layout_id="e2e_v17_layout",
            base_xmlid="PACK_ROM_01",
        )


reg = RomImageResolverRegistry((_XmlidOnlyResolver(),))
ctx = _ResolveCtx(image_bytes=b"\x00" * 64, pack=pack, explicit_base=False, warnings=[])
mat_base, mat_res = _run_image_resolvers(ctx, None, reg)
assert mat_base is pack_def
assert mat_res is not None
assert mat_res.base_definition is pack_def
assert mat_res.base_xmlid == "PACK_ROM_01"
assert mat_res.resolver_id == "e2e.v17.xmlid_only"

# 9. nulz_e2e_rom_builder V17 base_xmlid alignment, overlay/flash providers, and manifest.
from pathlib import Path

from lab.plugins.nulz_e2e_rom_builder.nulz_e2e_rom_builder.images import (
    V17_CALVAR_ROM_ID,
    V17_FALLBACK_ROM_ID,
    V17_ROM_ID,
    V17_ROM_IDS,
    V17_SUPER_ROM_ID,
    build_v17_calvar_rom,
    build_v17_fallback_rom,
    build_v17_stock_rom,
    build_v17_superseded_rom,
)
from nulz.rom.overlays import resolve_rom_image
from nulz.rom.providers import default_format_registry
from nulz_studio_sdk import (
    PluginHost,
    RomBuilderRequest,
    RomBuilderTargetBaseImageError,
)

lab_plugins_dir = Path(sys.argv[1])
rb_host = PluginHost(rom_formats=default_format_registry())
rb_recs = rb_host.load_core(
    include_entry_points=False,
    plugin_dirs=(lab_plugins_dir,),
    enabled_ids=("nulz.e2e.rom_builder",),
)
assert any(r.plugin_id == "nulz.e2e.rom_builder" and r.state == "loaded" for r in rb_recs)

rb_defs_path = (
    lab_plugins_dir / "nulz_e2e_rom_builder" / "nulz_e2e_rom_builder" / "fixtures" / "rom-defs.json"
)
rb_pack = rb_host.rom_formats.load_mixed(rb_defs_path)
rb_provider = rb_host.rom_builders.get("nulz.e2e.rom_builder.provider")
rb_flash = rb_host.flash_providers.get("e2e.rb.flash")
assert rb_provider is not None
assert rb_flash is not None
assert V17_ROM_IDS <= set(rb_flash.supported_ecus), rb_flash.supported_ecus

for raw_img, exp_base_xmlid in (
    (build_v17_stock_rom(), V17_ROM_ID),
    (build_v17_fallback_rom(), V17_FALLBACK_ROM_ID),
    (build_v17_calvar_rom(), V17_ROM_ID),
    (build_v17_superseded_rom(), V17_ROM_ID),
):
    rb_warns: list[str] = []
    res_base, res_info = resolve_rom_image(
        raw_img,
        rb_pack,
        resolver_registry=rb_host.rom_image_resolvers,
        overlay_registry=rb_host.rom_overlay_providers,
        warnings=rb_warns,
    )
    assert res_base is not None and res_base.rom_id.xmlid == exp_base_xmlid, (
        exp_base_xmlid,
        res_base,
        rb_warns,
    )
    assert res_info is not None and res_info.base_xmlid == exp_base_xmlid, res_info
    insp_v17 = rb_provider.inspect(raw_img)
    assert insp_v17 is not None and insp_v17.resolution is not None
    assert insp_v17.resolution.base_xmlid == exp_base_xmlid, insp_v17.resolution

# Superseded V17 build without target base reports E2E_RB_V17 (not E2E_RB_ROOMY).
try:
    rb_provider.build(
        build_v17_superseded_rom(),
        RomBuilderRequest(selected_features=(), confirm_superseded=True),
    )
except RomBuilderTargetBaseImageError as exc:
    assert V17_ROM_ID in str(exc) and "E2E_RB_ROOMY" not in str(exc), str(exc)
else:
    raise AssertionError("Expected RomBuilderTargetBaseImageError for V17 superseded build")

# V17 build manifest uses v17_opts cleanly; built image resolves with overlays; rollback pool=0.
v17_built = rb_provider.build(
    build_v17_stock_rom(),
    RomBuilderRequest(
        selected_features=("live_tuning", "can_telemetry"),
        feature_options={
            "can_telemetry": {"base_can_id": 0x6E0, "tx_rate_hz": 120},
            "map_switching": {"enable_mspe": True},
        },
    ),
)
assert v17_built.manifest["enable_mspe"] is False, v17_built.manifest
assert v17_built.manifest["tick_divisor"] == 120, v17_built.manifest
assert v17_built.manifest["tx_rate_hz"] == 120, v17_built.manifest
assert v17_built.manifest["scale_gain_x100"] == 100, v17_built.manifest
assert v17_built.manifest["lt_pool_size"] == 3584, v17_built.manifest
assert v17_built.resolution is not None and v17_built.resolution.base_xmlid == V17_ROM_ID

built_base, built_res = resolve_rom_image(
    v17_built.rom_bytes,
    rb_pack,
    resolver_registry=rb_host.rom_image_resolvers,
    overlay_registry=rb_host.rom_overlay_providers,
)
assert built_base is not None and built_base.rom_id.xmlid == V17_ROM_ID
assert built_res is not None and built_res.overlay is not None
assert built_res.overlay.live_tuning is not None
assert {t.id for t in built_res.overlay.added_tables} >= {
    "patch:can_telemetry:enabled",
    "patch:can_telemetry:base_can_id",
    "patch:live_tuning:pool_size",
}

v17_rb = rb_provider.build(
    v17_built.rom_bytes,
    RomBuilderRequest(selected_features=()),
)
assert v17_rb.action_kind == "rollback_to_stock"
assert v17_rb.manifest["lt_pool_size"] == 0, v17_rb.manifest
assert v17_rb.manifest["enable_mspe"] is False, v17_rb.manifest
assert v17_rb.resolution is not None and v17_rb.resolution.base_xmlid == V17_ROM_ID

print(
    json.dumps(
        {
            "ok": True,
            "sdk_version": SDK_VERSION,
            "plugin_api_version": PLUGIN_API_VERSION,
            "pyside6_imported": any(
                k == "PySide6" or k.startswith("PySide6.") for k in sys.modules
            ),
            "shiboken6_imported": any(
                k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules
            ),
        }
    )
)
"""


def test_sdk_v17_rom_builder_contracts_and_resolver_materialization(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    """Verify SDK 1.7.0 models, validations, metadata resolution, and resolver materialization."""
    if studio_bin is not None:
        reason = "SDK 1.7.0 Python contract probe requires --studio-dir source checkout."
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    data = _run_studio_json(
        studio_dir,
        studio_python,
        _CONTRACT_PROBE_SCRIPT,
        args=[str(_LAB_PLUGINS_DIR)],
    )
    assert data["ok"] is True
    assert data["sdk_version"] == "1.7.0"
    assert data["plugin_api_version"] == "1.7"
    assert data["pyside6_imported"] is False
    assert data["shiboken6_imported"] is False


def test_rom_builder_sdk_v17_auto_slider_hex_advanced_and_budget_dedup(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify Auto slider/spinbox, hex Advanced options, Reset, and budget banner dedup."""
    v17_path = tmp_path / "v17_stock.bin"
    v17_path.write_bytes(build_v17_stock_rom())
    built_path = tmp_path / "v17_built.bin"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
    )
    client = session.client

    try:
        _open_rom_builder_from_menu(client)
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", v17_path)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)

        # 1. Select live_tuning -> verify _AutoIntRangeEditor sub-widgets in Auto mode.
        client.click({"ui_id": "dialog.rom_builder.feature.live_tuning"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.live_tuning", checked=True)

        auto_id = "dialog.rom_builder.option.live_tuning.lt_pool_size.auto"
        eff_id = "dialog.rom_builder.option.live_tuning.lt_pool_size.effective"
        slider_id = "dialog.rom_builder.option.live_tuning.lt_pool_size.slider"
        spinbox_id = "dialog.rom_builder.option.live_tuning.lt_pool_size.spinbox"
        kib_id = "dialog.rom_builder.option.live_tuning.lt_pool_size.kib_hint"

        auto_info = _wait_widget_visible(client, auto_id, visible=True)
        assert auto_info.get("checked") is True
        assert auto_info.get("text") == "Auto (Maximum Fit)"

        eff_info = _wait_widget_text(client, eff_id, "4,096 B (4 KiB)", exact=True)
        assert eff_info.get("visible") is True
        kib_info = _wait_widget_text(client, kib_id, "4 KiB", exact=True)
        assert kib_info.get("enabled") is False

        slider_info = _wait_widget_enabled(client, slider_id, enabled=False)
        spin_info = _wait_widget_enabled(client, spinbox_id, enabled=False)
        assert slider_info.get("visible") is True
        assert spin_info.get("value") == 4096

        pool_badge = _wait_widget_text(
            client, "dialog.rom_builder.budget.ram.pool_badge", "4 KiB", exact=False
        )
        assert pool_badge.get("visible") is True

        # 2. Toggle can_telemetry on -> Auto pool shrinks live to 3,584 B (3.5 KiB).
        client.click({"ui_id": "dialog.rom_builder.feature.can_telemetry"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.can_telemetry", checked=True)
        _wait_widget_text(client, eff_id, "3,584 B (3.5 KiB)", exact=True)
        _wait_widget_text(client, kib_id, "3.5 KiB", exact=True)
        _wait_widget_value(client, spinbox_id, 3584)
        assert client.get_widget_info({"ui_id": spinbox_id}).get("enabled") is False

        # 3. Uncheck Auto -> manual spinbox + slider edits -> re-check Auto restores 3,584 B.
        client.click({"ui_id": auto_id})
        _wait_checkbox_state(client, auto_id, checked=False)
        _wait_widget_enabled(client, slider_id, enabled=True)
        _wait_widget_enabled(client, spinbox_id, enabled=True)
        _wait_widget_enabled(client, kib_id, enabled=True)

        client.set_value({"ui_id": spinbox_id}, 2048)
        _wait_widget_text(client, eff_id, "2,048 B (2 KiB)", exact=True)
        _wait_widget_text(client, kib_id, "2 KiB", exact=True)
        _wait_widget_value(client, slider_id, (2048 - 256) // 64)

        # Slider tick 20 -> 256 + 20 * 64 = 1,536 B (1.5 KiB) via debounce flush.
        client.set_value({"ui_id": slider_id}, 20)
        _wait_widget_text(client, eff_id, "1,536 B (1.5 KiB)", exact=True)
        _wait_widget_text(client, kib_id, "1.5 KiB", exact=True)
        _wait_widget_value(client, spinbox_id, 1536)

        client.click({"ui_id": auto_id})
        _wait_checkbox_state(client, auto_id, checked=True)
        _wait_widget_enabled(client, slider_id, enabled=False)
        _wait_widget_enabled(client, spinbox_id, enabled=False)
        _wait_widget_text(client, eff_id, "3,584 B (3.5 KiB)", exact=True)
        _wait_widget_text(client, kib_id, "3.5 KiB", exact=True)

        # 4. Collapsible Advanced section on can_telemetry + _HexSpinBox + Reset.
        adv_toggle_id = "dialog.rom_builder.options.can_telemetry.advanced_toggle"
        adv_badge_id = "dialog.rom_builder.options.can_telemetry.advanced_badge"
        adv_reset_id = "dialog.rom_builder.options.can_telemetry.advanced_reset"
        can_hex_id = "dialog.rom_builder.option.can_telemetry.base_can_id"
        tx_rate_id = "dialog.rom_builder.option.can_telemetry.tx_rate_hz"

        toggle_info = _wait_widget_visible(client, adv_toggle_id, visible=True)
        assert toggle_info.get("checked") is False
        assert toggle_info.get("text") == "\u25b8 Advanced"
        _wait_widget_text(client, adv_badge_id, "Defaults", exact=True)
        _wait_widget_visible(client, adv_reset_id, visible=False)
        _wait_widget_visible(client, can_hex_id, visible=False)

        client.click({"ui_id": adv_toggle_id})
        _wait_checkbox_state(client, adv_toggle_id, checked=True)
        _wait_widget_text(client, adv_toggle_id, "\u25be Advanced", exact=True)

        hex_info = _wait_widget_visible(client, can_hex_id, visible=True)
        assert hex_info.get("class") == "_HexSpinBox", hex_info
        assert hex_info.get("value") == 0x6F0
        assert hex_info.get("properties", {}).get("role") == "mono"
        assert _spinbox_lineedit_text(client, can_hex_id) == "0x6F0"
        _wait_widget_visible(client, adv_reset_id, visible=False)

        # Modify base_can_id -> 0x6E0 ("1 custom", Reset visible), then tx_rate_hz -> "2 custom".
        client.set_value({"ui_id": can_hex_id}, 0x6E0)
        _wait_widget_value(client, can_hex_id, 0x6E0)
        assert _spinbox_lineedit_text(client, can_hex_id) == "0x6E0"
        _wait_widget_visible(client, adv_reset_id, visible=True)
        _wait_widget_text(client, adv_badge_id, "1 custom", exact=True)

        client.set_value({"ui_id": tx_rate_id}, 100)
        _wait_widget_value(client, tx_rate_id, 100)
        _wait_widget_text(client, adv_badge_id, "2 custom", exact=True)

        # Click Reset -> restores 0x6F0 and 50 Hz, hides Reset, badge returns to Defaults.
        client.click({"ui_id": adv_reset_id})
        _wait_widget_visible(client, adv_reset_id, visible=False)
        _wait_widget_text(client, adv_badge_id, "Defaults", exact=True)
        _wait_widget_value(client, can_hex_id, 0x6F0)
        assert _spinbox_lineedit_text(client, can_hex_id) == "0x6F0"
        _wait_widget_value(client, tx_rate_id, 50)

        # Re-apply custom 0x6E0 so the final build verifies hex option propagation into bytes.
        client.set_value({"ui_id": can_hex_id}, 0x6E0)
        _wait_widget_text(client, adv_badge_id, "1 custom", exact=True)

        # 5a. Flash overflow -> overflow_banner visible, diagnostics_label hidden (dedup).
        client.click({"ui_id": "dialog.rom_builder.feature.big_overflow_feature"})
        _wait_checkbox_state(
            client, "dialog.rom_builder.feature.big_overflow_feature", checked=True
        )

        ovf_banner = _wait_widget_visible(
            client, "dialog.rom_builder.budget.flash.overflow_banner", visible=True
        )
        ovf_text = str(ovf_banner.get("text", ""))
        assert "Capacity Exceeded" in ovf_text, ovf_text
        assert "Oversized Flash Payload exceeds available Flash by" in ovf_text, ovf_text
        _wait_widget_text(
            client, "dialog.rom_builder.budget.flash.status", "Overflow +", exact=False
        )
        _wait_widget_visible(client, "dialog.rom_builder.diagnostics_label", visible=False)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=False)

        # 5b. Mixed diagnostics with Flash overflow + non-budget warning -> diagnostics_label
        #     shows only the warning without duplicating the Flash budget_exceeded error.
        client.set_value({"ui_id": tx_rate_id}, 200)
        _wait_widget_value(client, tx_rate_id, 200)
        flash_mixed_diag = _wait_widget_visible(
            client, "dialog.rom_builder.diagnostics_label", visible=True
        )
        flash_mixed_txt = str(flash_mixed_diag.get("text", ""))
        assert "High CAN telemetry TX rate (200 Hz)" in flash_mixed_txt, flash_mixed_txt
        assert "Oversized Flash Payload" not in flash_mixed_txt, flash_mixed_txt
        _wait_widget_visible(
            client, "dialog.rom_builder.budget.flash.overflow_banner", visible=True
        )
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=False)

        # Clear warning and Flash overflow before verifying RAM overflow dedup.
        client.set_value({"ui_id": tx_rate_id}, 50)
        _wait_widget_value(client, tx_rate_id, 50)
        _wait_widget_visible(client, "dialog.rom_builder.diagnostics_label", visible=False)

        client.click({"ui_id": "dialog.rom_builder.feature.big_overflow_feature"})
        _wait_checkbox_state(
            client, "dialog.rom_builder.feature.big_overflow_feature", checked=False
        )
        _wait_widget_visible(
            client, "dialog.rom_builder.budget.flash.overflow_banner", visible=False
        )
        _wait_widget_text(client, "dialog.rom_builder.budget.flash.status", "Fits", exact=True)

        # 5c. RAM overflow -> ram.overflow_banner visible, diagnostics_label hidden (dedup).
        client.click({"ui_id": auto_id})
        _wait_checkbox_state(client, auto_id, checked=False)
        client.set_value({"ui_id": spinbox_id}, 4096)
        _wait_widget_value(client, spinbox_id, 4096)

        ram_ovf = _wait_widget_visible(
            client, "dialog.rom_builder.budget.ram.overflow_banner", visible=True
        )
        ram_ovf_text = str(ram_ovf.get("text", ""))
        assert "Capacity Exceeded" in ram_ovf_text, ram_ovf_text
        assert "Live Tuning pool (4,096 B) exceeds remaining RAM by 512 B." in ram_ovf_text, (
            ram_ovf_text
        )
        _wait_widget_text(
            client, "dialog.rom_builder.budget.ram.status", "Overflow +512 B", exact=True
        )
        _wait_widget_visible(client, "dialog.rom_builder.diagnostics_label", visible=False)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=False)

        # 5d. Mixed diagnostics with RAM overflow + non-budget warning -> diagnostics_label
        #     shows only the warning without duplicating the RAM budget_exceeded error.
        client.set_value({"ui_id": tx_rate_id}, 200)
        _wait_widget_value(client, tx_rate_id, 200)
        ram_mixed_diag = _wait_widget_visible(
            client, "dialog.rom_builder.diagnostics_label", visible=True
        )
        ram_mixed_txt = str(ram_mixed_diag.get("text", ""))
        assert "High CAN telemetry TX rate (200 Hz)" in ram_mixed_txt, ram_mixed_txt
        assert "Live Tuning pool" not in ram_mixed_txt, ram_mixed_txt
        assert "exceeds remaining RAM" not in ram_mixed_txt, ram_mixed_txt
        ram_ovf_still = _wait_widget_visible(
            client, "dialog.rom_builder.budget.ram.overflow_banner", visible=True
        )
        assert "Live Tuning pool (4,096 B) exceeds remaining RAM by 512 B." in str(
            ram_ovf_still.get("text", "")
        )
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=False)

        # 6. Clear warning & RAM overflow and complete a live build verifying ROM integrity.
        client.set_value({"ui_id": tx_rate_id}, 50)
        _wait_widget_value(client, tx_rate_id, 50)
        _wait_widget_visible(client, "dialog.rom_builder.diagnostics_label", visible=False)

        client.click({"ui_id": auto_id})
        _wait_checkbox_state(client, auto_id, checked=True)
        _wait_widget_visible(client, "dialog.rom_builder.budget.ram.overflow_banner", visible=False)
        _wait_widget_text(client, "dialog.rom_builder.budget.ram.status", "Fits", exact=True)
        _wait_widget_text(client, eff_id, "3,584 B (3.5 KiB)", exact=True)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)

        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)
        summary_txt = str(
            client.get_widget_info({"ui_id": "dialog.rom_builder.result_summary"}).get("text", "")
        )
        assert "Checksums: OK" in summary_txt, summary_txt
        assert "2 features" in summary_txt, summary_txt

        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(built_path))
        client.click({"ui_id": "dialog.rom_builder.save_btn"})
        client.wait_for_no_modal()

        built_bytes = built_path.read_bytes()
        assert read_stored_checksum(built_bytes) == compute_sum16_be(built_bytes)
        hdr = parse_patch_header(built_bytes)
        assert hdr is not None
        assert set(hdr.enabled_features) == {"live_tuning", "can_telemetry"}
        assert hdr.base_can_id == 0x6E0
        assert hdr.lt_pool_size == 3584
    finally:
        _dismiss_modals(session)


def test_rom_builder_sdk_v17_vehicle_metadata_fallback_calvar_and_superseded(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify Step 1/2 vehicle metadata, base_definition fallback, calvar, and superseded."""
    v17_path = tmp_path / "v17_stock.bin"
    v17_path.write_bytes(build_v17_stock_rom())
    fallback_path = tmp_path / "v17_fallback.bin"
    fallback_path.write_bytes(build_v17_fallback_rom())
    calvar_path = tmp_path / "v17_calvar.bin"
    calvar_path.write_bytes(build_v17_calvar_rom())
    super_path = tmp_path / "v17_super.bin"
    super_path.write_bytes(build_v17_superseded_rom())

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
    )
    client = session.client

    try:
        # 1. E2E_RB_V17: explicit vehicle + factory_config on Step 1 & single-line Step 2 context.
        _open_rom_builder_from_menu(client)
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", v17_path)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        v17_details = str(
            _wait_widget_text(client, "dialog.rom_builder.source_details", V17_ROM_ID).get(
                "text", ""
            )
        )
        assert f"ROM ID: {V17_ROM_ID}" in v17_details, v17_details
        assert "Vehicle: Nulz Apex 370GT Sport Touring (2011-2013, JDM)" in v17_details, v17_details
        assert "Engine / Drivetrain: 3.7L DOHC V6 \u00b7 7AT \u00b7 4WD" in v17_details, v17_details
        assert "Factory Config:" in v17_details, v17_details
        assert "VDC" in v17_details, v17_details
        assert "Knock Sensor: Dual-bank" in v17_details, v17_details
        assert "Adaptive Cruise" in v17_details, v17_details
        assert "Image Match: Known Stock" in v17_details, v17_details
        assert "MCU: E2E_MCU59" in v17_details, v17_details

        # Advance to Step 2 and verify single-line ElidedContextLabel source_context bar.
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)
        ctx_info = _wait_widget_visible(client, "dialog.rom_builder.source_context", visible=True)
        assert ctx_info.get("class") == "ElidedContextLabel", ctx_info
        wrap_query = client.query(
            {
                "ui_id": "dialog.rom_builder.source_context",
                "properties": {"wordWrap": False},
            }
        )
        assert wrap_query.get("count") == 1, (
            f"Expected wordWrap=False on source_context: {ctx_info}"
        )
        geom = ctx_info.get("geometry")
        assert isinstance(geom, dict) and int(geom.get("h", 999)) < 40, ctx_info

        ctx_text = str(ctx_info.get("text", ""))
        ctx_tip = str(ctx_info.get("tooltip", ""))
        for expected in (
            V17_ROM_ID,
            "Nulz Apex 370GT Sport Touring (2011-2013, JDM)",
            "3.7L DOHC V6 \u00b7 7AT \u00b7 4WD",
            "E2E_MCU59",
            "Known Stock",
        ):
            assert expected in ctx_text, (expected, ctx_text)
            assert expected in ctx_tip, (expected, ctx_tip)

        # Return to Step 1 via Change ROM...
        client.click({"ui_id": "dialog.rom_builder.change_source_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.source", visible=True)

        # 2. E2E_RB_V17_FALLBACK: vehicle=None -> base_definition.rom_id fallback
        #    + omitted effective_feature_options dynamic RAM pool fallback & 1-option Advanced.
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", fallback_path)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        fb_details = str(
            _wait_widget_text(client, "dialog.rom_builder.source_details", V17_FALLBACK_ROM_ID).get(
                "text", ""
            )
        )
        assert f"ROM ID: {V17_FALLBACK_ROM_ID}" in fb_details, fb_details
        assert "Vehicle: Nulz Fallback Coupe GT Sport (2012, USDM)" in fb_details, fb_details
        assert "Engine / Drivetrain: 3.5L DOHC V6 \u00b7 7AT \u00b7 AWD" in fb_details, fb_details
        assert "Image Match: Known Stock" in fb_details, fb_details
        assert "MCU: E2E_MCU59" in fb_details, fb_details
        assert "Factory Config:" not in fb_details, fb_details

        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)
        client.click({"ui_id": "dialog.rom_builder.feature.live_tuning"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.live_tuning", checked=True)
        _wait_widget_text(
            client,
            "dialog.rom_builder.option.live_tuning.lt_pool_size.effective",
            "4,096 B (4 KiB)",
            exact=True,
        )
        client.click({"ui_id": "dialog.rom_builder.feature.can_telemetry"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.can_telemetry", checked=True)
        _wait_widget_text(
            client,
            "dialog.rom_builder.option.live_tuning.lt_pool_size.effective",
            "3,584 B (3.5 KiB)",
            exact=True,
        )
        _wait_widget_text(
            client,
            "dialog.rom_builder.options.can_telemetry.advanced_badge",
            "Default",
            exact=True,
        )
        client.click({"ui_id": "dialog.rom_builder.options.can_telemetry.advanced_toggle"})
        _wait_widget_visible(
            client, "dialog.rom_builder.option.can_telemetry.base_can_id", visible=True
        )
        client.set_value({"ui_id": "dialog.rom_builder.option.can_telemetry.base_can_id"}, 0x6E0)
        _wait_widget_text(
            client,
            "dialog.rom_builder.options.can_telemetry.advanced_badge",
            "Custom",
            exact=True,
        )
        client.click({"ui_id": "dialog.rom_builder.options.can_telemetry.advanced_reset"})
        _wait_widget_text(
            client,
            "dialog.rom_builder.options.can_telemetry.advanced_badge",
            "Default",
            exact=True,
        )
        client.click({"ui_id": "dialog.rom_builder.change_source_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.source", visible=True)

        # 3. E2E_RB_V17_CALVAR: calibration_variant -> Base Family + MCU only (no donor leak).
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", calvar_path)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        cv_details = str(
            _wait_widget_text(client, "dialog.rom_builder.source_details", V17_CALVAR_ROM_ID).get(
                "text", ""
            )
        )
        assert f"ROM ID: {V17_CALVAR_ROM_ID}" in cv_details, cv_details
        assert "Base Family: Nulz V6 Base Family" in cv_details, cv_details
        assert "Image Match: Calibration Variant" in cv_details, cv_details
        assert "MCU: E2E_MCU58" in cv_details, cv_details
        assert "Vehicle:" not in cv_details, cv_details
        assert "Engine / Drivetrain:" not in cv_details, cv_details
        for leaked in (
            "DonorMake",
            "DonorSedan",
            "DonorSub",
            "DonorTrim",
            "3.8L Donor V6",
            "6MT",
            "RWD",
        ):
            assert leaked not in cv_details, (leaked, cv_details)

        # 4. E2E_RB_V17_SUPER: superseded_detail shows Upgrade Path, Source, and Target.
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", super_path)
        _wait_widget_visible(client, "dialog.rom_builder.superseded_card", visible=True)
        sup_detail = str(
            _wait_widget_text(client, "dialog.rom_builder.superseded_detail", V17_SUPER_ROM_ID).get(
                "text", ""
            )
        )
        assert (
            f"Upgrade Path: {V17_SUPER_ROM_ID} \u2192 {V17_ROM_ID} (factory-update)" in sup_detail
        ), sup_detail
        assert (
            "Source: Nulz Apex 350GT Base (2010, JDM) \u00b7 3.5L DOHC V6 \u00b7 5AT \u00b7 "
            "RWD \u00b7 Standard Cruise" in sup_detail
        ), sup_detail
        assert (
            "Target: Nulz Apex 370GT Sport Touring (2011-2013, JDM) \u00b7 3.7L DOHC V6 \u00b7 "
            "7AT \u00b7 4WD \u00b7 VDC \u00b7 Knock Sensor: Dual-bank \u00b7 Adaptive Cruise"
            in sup_detail
        ), sup_detail
        assert "Transmission:" not in sup_detail, sup_detail
        assert "Drivetrain:" not in sup_detail, sup_detail

        client.click({"ui_id": "dialog.rom_builder.cancel_btn"})
        client.wait_for_no_modal()
    finally:
        _dismiss_modals(session)
