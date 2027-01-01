-- Independent observer for check_reaper_mcp.py. Never run against a user's project.
local r = reaper
local root = assert(os.getenv("SOUNDEXPLORER_DATA_HOME"))
local project, path = r.EnumProjects(-1, "")
local function isolated()
  local p, name = r.EnumProjects(-1, "")
  return p == project and name == path and path:lower() == (root.."\\QA.rpp"):lower()
      and r.GetResourcePath():lower() == root:lower() and not r.EnumProjects(1, "")
end
if not isolated() or r.CountTracks(project) ~= 0 then return end

local function publish(name, text)
  local f = assert(io.open(root.."/"..name..".tmp", "wb"))
  f:write(text)
  f:close()
  assert(os.rename(root.."/"..name..".tmp", root.."/"..name))
end

local function setup()
  assert(r.GetSetProjectInfo(project, "PROJECT_SRATE", 0, false) == 48000)
  r.Undo_BeginBlock2(project)
  r.SetMediaTrackInfo_Value(r.GetMasterTrack(project), "I_NCHAN", 8)
  for i, channels in ipairs({2, 2, 6, 8, 2}) do
    r.InsertTrackAtIndex(i-1, false)
    local track = r.GetTrack(project, i-1)
    r.GetSetMediaTrackInfo_String(track, "P_NAME", "QA "..i, true)
    r.SetMediaTrackInfo_Value(track, "I_NCHAN", channels)
  end
  local first = r.GetTrack(project, 0)
  if r.file_exists(root.."/Effects/HeDa/gain") then
    assert(r.TrackFX_AddByName(first, "JS: HeDa/gain", false, -1) == 0, "JSFX unavailable")
    assert(r.TrackFX_SetParam(first, 0, 0, -6))
  end
  local midi = assert(r.CreateNewMIDIItemInProj(r.GetTrack(project, 4), 1, 2, false))
  r.SetMediaItemSelected(midi, true)
  r.SetOnlyTrackSelected(first)
  r.SetEditCurPos(12, false, false)
  r.GetSet_LoopTimeRange2(project, true, false, 5, 8, false)
  r.AddProjectMarker2(project, false, 9.25, 0, "A", 7, 0)
  r.AddProjectMarker2(project, false, 6.5, 0, "B", 42, 0)
  r.AddProjectMarker2(project, true, 4, 10, "Region", 11, 0)
  r.AddProjectMarker2(project, false, 13, 0, "C", 33, 0)
  r.AddProjectMarker2(project, false, 14, 0, "D", 33, 0)
  r.GetSetProjectInfo(project, "RENDER_BOUNDSFLAG", 1, true)
  r.GetSetProjectInfo(project, "RENDER_TAILFLAG", 0, true)
  r.GetSetProjectInfo(project, "RENDER_SRATE", 48000, true)
  r.GetSetProjectInfo_String(project, "RENDER_FORMAT", "ZXZhdxgAAQ==", true)
  r.GetSetProjectInfo_String(project, "RENDER_FILE", root, true)
  r.Undo_EndBlock2(project, "QA fixture", -1)
  r.Main_SaveProject(project, false)
  publish("ready", r.GetAppVersion())
end

-- Start at the exact item position to avoid subtracting two rounded timeline times.
local function capture(track, item, name, take)
  local channels = math.floor(r.GetMediaTrackInfo_Value(track, "I_NCHAN"))
  local accessor
  if take then accessor = assert(r.CreateTakeAudioAccessor(take))
  else accessor = assert(r.CreateTrackAudioAccessor(track)) end
  local samples = r.new_array(1024 * channels)
  local start = take and r.GetAudioAccessorStartTime(accessor) or r.GetMediaItemInfo_Value(item, "D_POSITION")
  local frames = math.floor(r.GetMediaItemInfo_Value(item, "D_LENGTH") * 48000 + .5)
  local f = assert(io.open(root.."/"..name..".f32", "wb"))
  for offset=0, frames-1, 1024 do
    local n = math.min(1024, frames-offset)
    samples.clear()
    assert(r.GetAudioAccessorSamples(accessor, 48000, channels, start+offset/48000, n, samples) >= 0)
    local data = samples.table(1, n*channels)
    for i, value in ipairs(data) do data[i] = string.pack("<f", value) end
    f:write(table.concat(data))
  end
  f:close()
  r.DestroyAudioAccessor(accessor)
end

local function inspect(name)
  assert(r.Undo_CanUndo2(project) == "SoundExplorer - insert clips", "Unexpected undo history")
  local rows = {}
  local channels = r.CountTrackMediaItems(r.GetTrack(project, 2)) == 0 and 2 or 8
  r.GetSetProjectInfo(project, "RENDER_CHANNELS", channels, true)
  r.GetSetProjectInfo_String(project, "RENDER_PATTERN", name, true)
  r.Main_SaveProjectEx(project, root.."/"..name..".rpp", 0)
  -- File: Render project, using the most recent render settings, auto-close render dialog.
  local _, target = r.GetSetProjectInfo_String(project, "RENDER_TARGETS", "", false)
  assert(target:gsub("\\","/") == (root.."/"..name..".wav"):gsub("\\","/"), target)
  r.Main_OnCommand(42230, 0)
  assert(r.file_exists(target), "Render unavailable")
  for i=0,3 do
    local track = r.GetTrack(project, i)
    for j=0,r.CountTrackMediaItems(track)-1 do
      local item = r.GetTrackMediaItem(track, j)
      local _, id = r.GetSetMediaItemInfo_String(item, "GUID", "", false)
      -- At abutting boundaries a track accessor may include the neighbouring item.
      local separate = r.CountTrackMediaItems(track) > 1
      capture(track, item, name..id, separate and r.GetActiveTake(item) or nil)
      for k=0,r.CountTakes(item)-1 do
        local take = r.GetTake(item,k)
        local _, guid = r.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
        local src = r.GetMediaItemTake_Source(take)
        if take ~= r.GetActiveTake(item) then capture(track, item, name..guid, take) end
        rows[#rows+1] = table.concat({
          id, guid, r.GetTrackGUID(track), r.GetMediaItemInfo_Value(item, "D_POSITION"),
          r.GetMediaItemInfo_Value(item, "D_LENGTH"), r.GetMediaItemInfo_Value(item, "D_SNAPOFFSET"),
          r.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"), r.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE"),
          r.GetMediaItemInfo_Value(item, "B_LOOPSRC"), take == r.GetActiveTake(item) and 1 or 0,
          r.GetMediaSourceFileName(src), r.GetTakeName(take),
          r.GetMediaItemInfo_Value(item, "D_FADEINLEN"), r.GetMediaItemInfo_Value(item, "D_FADEOUTLEN")
        }, "\t")
      end
    end
  end
  assert(r.Undo_CanUndo2(project) == "SoundExplorer - insert clips")
  r.Undo_DoUndo2(project)
  assert(r.CountMediaItems(project) == 1, "Unexpected item count after undo")
  if r.file_exists(root.."/Effects/HeDa/gain") then
    local first = r.GetTrack(project, 0)
    assert(r.TrackFX_GetCount(first) == 1 and r.TrackFX_GetEnabled(first, 0))
    assert(r.TrackFX_GetParam(first, 0, 0) == -6, "FX changed")
  end
  publish(name..".tsv", table.concat(rows, "\n"))
end

local started, index = r.time_precise(), 1
local function monitor()
  if not isolated() then return end
  if r.file_exists(root.."/done") or r.time_precise()-started > 180 then
    r.Main_SaveProject(project, false)
    r.Main_OnCommand(40004, 0)
    return
  end
  local function tick()
    if index == 1 then setup() end
    local name = string.format("batch%02d", index-1)
    if index > 1 and not r.file_exists(root.."/"..name..".inspect") then return end
    if index > 1 then inspect(name) end
    index = index+1
  end
  if index then
    local ok, err = pcall(tick)
    if not ok then
      publish("failed", tostring(err))
      index = nil
    end
  end
  r.defer(monitor)
end
monitor()
