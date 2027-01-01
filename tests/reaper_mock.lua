-- Only the DAW API is simulated. The script under test handles real request files.
os.getenv=function(key) if key=="SOUNDEXPLORER_DATA_HOME" then return test_root end end
reaper={}
local r=reaper
local flags={}
function r.GetExtState(section,key) return flags[section..key] or "" end
function r.SetExtState(section,key,value,persist) assert(not persist) flags[section..key]=value end
function r.DeleteExtState(section,key,persist) assert(not persist) flags[section..key]=nil end
function r.atexit(fn) on_exit=fn end
local clock=0
function r.time_precise() clock=clock+1 return clock end
function r.defer(fn) tick=fn end
function r.RecursiveCreateDirectory() end
function r.EnumerateFiles(path,i) if i>=0 then return list_file(i) end end
function r.file_exists(path) return exists(path) end
function r.EnumProjects() return 1,"D:/Temp/Metal Test.rpp" end
function r.genGuid() return "project-1" end
function r.GetSet_LoopTimeRange2() return 5,8 end
version=17
function r.GetProjectStateChangeCount() return version end
function r.GetCursorPositionEx() return 12 end
project_rate=48000
function r.GetSetProjectInfo(p,key)
  if key=="PROJECT_SRATE_USE" then return 1 end
  if key=="PROJECT_SRATE" then return project_rate end
end
track_count=5
function r.CountTracks() return track_count end
function r.InsertTrackInProject(project,index,flags)
  assert(index==track_count and flags==0)
  track_count=track_count+1
end
function r.GetTrack(p,i) return i end
function r.GetTrackGUID(t) return "track"..t end
function r.GetTrackName(t) return true,"金属 "..t end
function r.IsTrackSelected() return true end
function r.GetMediaTrackInfo_Value() return 2 end
function r.CountSelectedMediaItems() return 0 end
function r.EnumProjectMarkers3(p,i)
  if i==0 then return 1,false,20,0,"FX",42 end
  if i==1 then return 2,true,4,10,"Region",42 end
  if i==2 then return 3,false,13,0,"C",33 end
  if i==3 then return 4,false,14,0,"D",33 end
  return 0
end
begun=0
ended=0
function r.Undo_BeginBlock2() begun=begun+1 end
function r.Undo_EndBlock2() ended=ended+1 end
function r.UpdateArrange() end
function r.PCM_Source_CreateFromFile(path) return path end
function r.GetMediaSourceSampleRate() return 96000 end
function r.GetMediaSourceNumChannels() return 2 end
function r.GetMediaSourceLength() return 2,false end
function r.PCM_Source_Destroy() end
added=0
takes=0
function r.AddMediaItemToTrack(track)
  added=added+1
  if added==fail_at then return nil end
  last_item={track=track,id="item"..added,D_FADEINLEN=0.01,D_FADEOUTLEN=0.01}
  return last_item
end
function r.GetMediaItemTrack(item) return item.track end
function r.SetMediaItemInfo_Value(item,key,v) item[key]=v return true end
function r.GetMediaItemInfo_Value(item,key) return item[key] end
function r.AddTakeToMediaItem(item)
  takes=takes+1
  last_take={id="take"..takes}
  return last_take
end
function r.SetMediaItemTake_Source(t,src) t.source=src return true end
function r.GetMediaItemTake_Source(t) return t.source end
function r.GetMediaSourceFileName(src) return src end
function r.GetSetMediaItemInfo_String(item) return true,item.id end
function r.GetSetMediaItemTakeInfo_String(take,key,value,write)
  if key=="GUID" then return true,take.id end
  if write then take[key]=value end
  return true,take[key]
end
function r.SetMediaItemTakeInfo_Value(take,key,v)
  if key=="B_REVERSE" then return false end
  return r.SetMediaItemInfo_Value(take,key,v)
end
r.GetMediaItemTakeInfo_Value=r.GetMediaItemInfo_Value
