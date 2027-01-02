"""One contract, validated again at the desktop boundary."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Id = Annotated[str, Field(min_length=1, max_length=128)]
Frame = Annotated[int, Field(ge=0, le=2**53)]
Seconds = Annotated[float, Field(ge=0, le=864000)]
Padding = Annotated[float, Field(ge=0, le=60000)]
CollectionName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f]+$")
]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_max_length=512)


class Page(Params):
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=50000)


class Search(Page):
    query: str = ""
    match_mode: Literal["auto", "exact", "prefix", "natural"] = "auto"
    exclude: list[Id] = Field(default_factory=list, max_length=16)
    libraries: list[Id] | None = Field(default=None, min_length=1, max_length=64)
    collection_id: int | None = None
    favorites_only: bool = False
    category: str = ""
    cat_id: str = ""
    channels: list[int] = Field(default_factory=list, max_length=32)
    duration_min_sec: Seconds = 0
    duration_max_sec: Seconds = 0
    sort: Literal["name", "duration", "brightness", "loudness_rms", "noisiness"] = "name"
    descending: bool = False


class SegmentSearch(Search):
    reference_asset_id: Id | None = None
    reference_clip_id: Id | None = None
    start_frame: Frame | None = None
    end_frame: Frame | None = None
    deduplicate: bool = True

    @model_validator(mode="after")
    def one_reference(self):
        if (self.reference_asset_id is None) == (self.reference_clip_id is None):
            raise ValueError("Specify one reference asset or Clip.")
        if (self.start_frame is None) != (self.end_frame is None):
            raise ValueError("Specify both segment boundaries or neither.")
        if self.end_frame is not None and self.start_frame is not None and self.start_frame >= self.end_frame:
            raise ValueError("The segment end must be after its start.")
        return self


class Similar(Search):
    asset_id: Id


class Reference(Params):
    start_frame: Frame = 0
    end_frame: Frame | None = None


class SuppliedWav(Reference):
    wav_base64: str = Field(min_length=44, max_length=11_184_812, repr=False)


class LoopSlices(Page):
    query: str = ""
    libraries: list[Id] | None = Field(default=None, min_length=1, max_length=64)
    reference_id: Id | None = None


class SimilarReference(Search):
    reference_id: Id


class PrepareAudio(Params):
    selection_id: Id
    asset_ids: list[Id] | None = Field(default=None, min_length=1, max_length=8)
    clip_ids: list[Id] | None = Field(default=None, min_length=1, max_length=8)

    @model_validator(mode="after")
    def one_order(self):
        if self.asset_ids and self.clip_ids:
            raise ValueError("Choose either ordered assets or ordered clips.")
        return self


class CommitAudio(Params):
    transfer_id: Id


class Assets(Params):
    asset_ids: list[Id] = Field(min_length=1, max_length=100)


class CreateCollection(Params):
    name: CollectionName


class CollectionTarget(Params):
    collection_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    name: CollectionName | None = None

    @model_validator(mode="after")
    def one_collection(self):
        if (self.collection_id is None) == (self.name is None):
            raise ValueError("Specify a collection ID or exact name.")
        return self


class SelectResults(Params):
    search_id: Id | None = None
    asset_ids: list[Id] | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def one_source(self):
        if sum((self.search_id is not None, self.asset_ids is not None, getattr(self, "use_selection", False))) != 1:
            raise ValueError("Choose exactly one source of files.")
        return self


class AddToCollection(CollectionTarget, SelectResults):
    use_selection: bool = False


class Analyze(Page):
    asset_id: Id
    mode: Literal["silence", "transient", "continuous", "loop_candidate"] = "transient"
    threshold_db: float = Field(default=-55, ge=-120, le=0)
    min_gap_ms: float = Field(default=60, ge=2, le=60000)
    min_duration_ms: float = Field(default=25, ge=2, le=600000)
    max_duration_ms: Seconds = 0
    window_sec: float = Field(default=2, ge=0.05, le=60)
    start_frame: Frame = 0
    end_frame: Frame | None = None


class Bounds(Params):
    start_frame: Frame | None = None
    end_frame: Frame | None = None
    start_sec: Seconds | None = None
    end_sec: Seconds | None = None
    anchor_frame: Frame | None = None
    pre_roll_ms: Padding = 0
    post_roll_ms: Padding = 0
    label: str = Field(default="", max_length=96)


class ClipSpec(Bounds):
    asset_id: Id
    region_id: Id | None = None
    snap_to: Literal["start", "onset", "peak"] = "start"


class Create(Params):
    clips: list[ClipSpec] = Field(min_length=1, max_length=100)


class Update(Bounds):
    clip_id: Id
    revision: int = Field(ge=1)


class Show(Params):
    search_id: Id | None = None
    asset_ids: list[Id] = Field(default_factory=list, max_length=100)
    clip_ids: list[Id] = Field(default_factory=list, max_length=100)
    reasons: list[str] = Field(default_factory=list, max_length=100)
    title: str = Field(default="Candidates", max_length=48)


class Select(Params):
    clip_id: Id
    zoom: bool = True


class SelectSegment(Params):
    segment_id: Id
    zoom: bool = True


class Audition(Params):
    action: Literal["play", "loop", "stop"]
    clip_id: Id | None = None
    asset_id: Id | None = None


class Audio(Params):
    clip_id: Id
    duration_sec: float = Field(default=3, gt=0, le=10)


class Placement(Params):
    clip_id: Id
    track_id: Id | None = None
    marker_id: int | None = None
    offset_ms: float = Field(default=0, ge=-86400000, le=86400000)
    speed: float = Field(default=1, gt=0.01, le=4)
    gain_db: float = Field(default=0, ge=-120, le=48)
    reverse: bool = False
    pan: float = Field(default=0, ge=-1, le=1)
    eq: dict | None = None


class Prepare(Params):
    project_id: Id
    mode: Literal["single", "sequence", "stack", "custom", "takes", "markers"] = "single"
    source_mode: Literal["reference", "render", "parameters"] = "reference"
    base_position: Literal["edit_cursor", "time_selection"] | Seconds = "edit_cursor"
    interval_sec: Seconds | None = None
    items: list[Placement] = Field(min_length=1, max_length=100)


class Plan(Params):
    plan_id: Id


class ReplaceItem(Params):
    item_id: Id
    take_id: Id | None = None
    clip_id: Id
    boundary: Literal["preserve", "trim", "pad", "reject"] = "preserve"
    speed: float = Field(default=1, gt=0.01, le=4)
    gain_db: float = Field(default=0, ge=-120, le=48)
    reverse: bool = False
    eq: dict | None = None


class PrepareReplace(Params):
    project_id: Id
    source_mode: Literal["reference", "render", "parameters"] = "reference"
    items: list[ReplaceItem] = Field(min_length=1, max_length=100)


class LayerItem(Params):
    clip_id: Id
    track_id: Id | None = None
    column: int = Field(default=0, ge=0, le=127)
    offset_ms: float = Field(default=0, ge=-86400000, le=86400000)
    speed: float = Field(default=1, gt=0.01, le=4)
    gain_db: float = Field(default=0, ge=-120, le=48)
    reverse: bool = False
    pan: float = Field(default=0, ge=-100, le=100)


class PrepareLayers(Params):
    project_id: Id
    source_mode: Literal["reference", "render", "parameters"] = "reference"
    boundary: Literal["preview", "trim", "pad", "reject"] = "preview"
    items: list[LayerItem] = Field(min_length=2, max_length=128)


class PrepareLoop(Params):
    project_id: Id
    source_mode: Literal["render", "reference"] = "render"
    base_position: Literal["edit_cursor", "time_selection"] | Seconds = "edit_cursor"
    items: list[Placement] = Field(min_length=1, max_length=100)


SELECTION_TOOLS = {"get_candidate_selection", "prepare_audio_transfer", "commit_audio_transfer"}
WORKSPACE_TOOLS = SELECTION_TOOLS | {"register_reference_audio"} | {"show_results", "select_results", "open_collection", "select_clip", "select_segment", "audition"}
COLLECTION_WRITES = {"create_collection", "add_to_collection"}

TOOLS = {
    "register_reference_wav": (
        SuppliedWav,
        "Use WAV bytes supplied by the user (base64, max 8 MiB, range <=30 s). No path or UI. "
        "Use the returned session reference_id with find_similar_reference or search_loop_slices.",
    ),
    "search_loop_slices": (
        LoopSlices,
        "Search previously analyzed Loop takes by file name and acoustic tags, optionally ranked against "
        "a reference_id. Returns source frames [start,end), not audio. Run Loop analysis first.",
    ),
    "register_reference_audio": (
        Reference,
        "Ask the user to pick a local WAV. Analyze a range [start_frame,end_frame) up to 30s. No path input.",
    ),
    "find_similar_reference": (SimilarReference, "Rank authorized analyzed files against a session reference_id."),
    "get_candidate_selection": (Params, "Snapshot 1-8 selected sources in table order, including a single waveform range. This is not approval to export."),
    "prepare_audio_transfer": (
        PrepareAudio,
        "Preview a source WAV transfer. Use selection_id and optionally ordered asset_ids or clip_ids covering exactly the selection. No writes.",
    ),
    "commit_audio_transfer": (CommitAudio, "Ask for desktop confirmation and export once to a relative directory under Transfer. Never retry automatically."),
    "get_library_permissions": (
        Params,
        "Read saved authorization for each library and MCP permissions in Settings > Integrations.",
    ),
    "get_context": (Params, "Read authorized workspace selection, current source frames, playback and permissions."),
    "list_libraries": (Params, "List permitted libraries and available shared collections."),
    "create_collection": (
        CreateCollection,
        "Create a shared collection or return its existing collection_id for the same exact name. Requires collections permission.",
    ),
    "add_to_collection": (
        AddToCollection,
        "Add whole files to a collection by collection_id or exact name. Choose one source: asset_ids, a search_id page, or use_selection=true for selected rows. Up to 100 files. Requires collections permission.",
    ),
    "open_collection": (
        CollectionTarget,
        "Open a collection in a desktop tab by collection_id or exact name. Shows files from authorized libraries.",
    ),
    "search_sounds": (
        Search,
        "Search authorized libraries. Auto recognizes Chinese queries, otherwise FTS words AND, | OR, quotes, -exclusions. Use natural for desktop parsing, prefix for word prefixes, exact for legacy FTS. Duration filters whole files.",
    ),
    "find_similar": (Similar, "Rank matching analyzed files by acoustic distance to an asset. Excludes the reference."),
    "find_similar_segments": (
        SegmentSearch,
        "Rank detected Takes by segment features against one asset range or saved Clip. Results keep source frames and can jump to the matched Take.",
    ),
    "inspect_sounds": (Assets, "Read technical metadata and available measured features in request order."),
    "analyze_regions": (
        Analyze,
        "Detect sound events or rank stable/loop windows. Times refer to source audio. Event durations are milliseconds. Onset and peak are estimates.",
    ),
    "create_clips": (
        Create,
        "Create non-destructive clips from regions, source frames [start,end), seconds, or entire assets. Padding is added outside these bounds. Use onset to align attacks.",
    ),
    "update_clip": (
        Update,
        "Edit a clip at its expected revision. Omitted bounds stay unchanged. Padding extends the new range.",
    ),
    "show_results": (
        Show,
        "Show a file or segment page, ordered assets or clips. Segment pages group ranges per file. Optional reasons match input order.",
    ),
    "select_results": (
        SelectResults,
        "Select source files without playback. Segment pages select distinct files. Use select_segment for one exact range.",
    ),
    "select_clip": (Select, "Open and select the clip's exact waveform range without playing."),
    "select_segment": (SelectSegment, "Open the exact source-frame range of a segment search hit without playing."),
    "audition": (Audition, "Play or loop one explicit clip or asset on the local device, or stop playback."),
    "preview_audio": (Audio, "Return up to 10 seconds of a clip to this client only if audio sharing is enabled."),
    "get_reaper_context": (Params, "Read active REAPER project, tracks, selection, cursor and markers."),
    "prepare_reaper_transfer": (
        Prepare,
        "Preview placements without writing. Track GUIDs override selected tracks. Offsets align anchors. Takes require equal lengths and snap offsets.",
    ),
    "commit_reaper_transfer": (
        Plan,
        "Apply one approved plan once. Check status if unknown. Never auto-retry by preparing another plan.",
    ),
    "get_transfer_status": (Plan, "Read the actual REAPER receipt for this session without resubmitting."),
    "prepare_reaper_replace": (
        PrepareReplace,
        "Preview replacement of selected REAPER Items and Takes. Source, length, project revision and IDs are checked before writing.",
    ),
    "prepare_reaper_layers": (
        PrepareLayers,
        "Preview columns of layered Clips or variations with common boundaries. Trim and pad actions require confirmation.",
    ),
    "prepare_reaper_loop": (
        PrepareLoop,
        "Preview a Loop transfer. Rendered WAV is used when REAPER cannot express the loop boundary or crossfade.",
    ),
}
