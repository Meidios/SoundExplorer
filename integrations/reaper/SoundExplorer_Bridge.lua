-- @description SoundExplorer Bridge
-- @version 1.3
-- Only fixed commands are decoded. Never evaluate queue data as Lua.
local r = reaper
-- Session-local guard also covers manual launches from another copy.
if r.GetExtState("SoundExplorer", "BridgeRunning") == "1" then return end
r.atexit(function() r.DeleteExtState("SoundExplorer", "BridgeRunning", false) end)
r.SetExtState("SoundExplorer", "BridgeRunning", "1", false)
local home = os.getenv("SOUNDEXPLORER_DATA_HOME") or (os.getenv("LOCALAPPDATA") .. "/SoundExplorer")
local root = home .. "/reaper-v1"
r.RecursiveCreateDirectory(root, 0)

local function field(value)
  return (tostring(value):gsub("([^A-Za-z0-9_%.%-])", function(c) return string.format("%%%02X", string.byte(c)) end))
end

local function line(...)
  local values = {...}
  for i, value in ipairs(values) do values[i] = field(value) end
  return table.concat(values, "\t") .. "\n"
end

local function decode(text)
  local rows = {}
  for raw in text:gmatch("[^\r\n]+") do
    local row = {}
    for x in (raw .. "\t"):gmatch("(.-)\t") do
      row[#row+1] = x:gsub("%%(%x%x)", function(h) return string.char(tonumber(h,16)) end)
    end
    rows[#rows+1] = row
  end
  return rows
end

local last, projectID
local function active()
  local project, path = r.EnumProjects(-1, "")
  if last ~= project then
    projectID = r.genGuid()
    last = project
  end
  return project, (path or ""):match("[^/\\]+$") or "Untitled"
end
local function itemID(item)
  return select(2, r.GetSetMediaItemInfo_String(item, "GUID", "", false))
end

local function snapshot(project, name)
  local a,b = r.GetSet_LoopTimeRange2(project,false,false,0,0,false)
  local rows = {line("context",projectID,name,r.GetProjectStateChangeCount(project),r.GetCursorPositionEx(project),a,b)}
  if r.InsertTrackInProject then rows[#rows+1] = line("feature","stems") end
  for i=0,r.CountTracks(project)-1 do
    local t = r.GetTrack(project,i)
    local _,label = r.GetTrackName(t)
    rows[#rows+1] = line("track",r.GetTrackGUID(t),label,r.IsTrackSelected(t) and 1 or 0,math.floor(r.GetMediaTrackInfo_Value(t,"I_NCHAN")))
  end
  for i=0,r.CountSelectedMediaItems(project)-1 do
    local item = r.GetSelectedMediaItem(project,i)
    local active_take = r.GetActiveTake and r.GetActiveTake(item) or nil
    local take_guid = active_take and select(2, r.GetSetMediaItemTakeInfo_String(active_take, "GUID", "", false)) or ""
    rows[#rows+1] = line("item",itemID(item),take_guid,r.GetTrackGUID(r.GetMediaItemTrack(item)),
        r.GetMediaItemInfo_Value(item,"D_POSITION"),r.GetMediaItemInfo_Value(item,"D_LENGTH"),
        r.GetMediaItemInfo_Value(item,"D_SNAPOFFSET") or 0,
        r.GetMediaItemInfo_Value(item,"D_FADEINLEN") or 0, r.GetMediaItemInfo_Value(item,"D_FADEOUTLEN") or 0)
  end
  local i=0
  while true do
    local n,region,pos,ending,label,id = r.EnumProjectMarkers3(project,i)
    if n==0 then break end
    rows[#rows+1] = line("marker",id,label,pos,ending,region and 1 or 0)
    i=i+1
  end
  return table.concat(rows)
end

local function number(x)
  local v=assert(tonumber(x))
  assert(v>=0 and v<1e10)
  return v
end
local function validate(project,rows)
  local tracks={}
  for i=0,r.CountTracks(project)-1 do
    local t=r.GetTrack(project,i)
    tracks[r.GetTrackGUID(t)]=t
  end
  local stems=rows[1][5]=="stems"
  assert(#rows>=2 and #rows<=(stems and 1033 or 101))
  for i=2,#rows do
    local row=rows[i]
    assert(#row>=10 and #row<=14 and row[1]=="clip" and row[2]:match("^clip_%x+$"))
    local ext=row[4]:lower():match("%.([%w]+)$")
    assert(({wav=true,flac=true,mp3=true,aiff=true,aif=true})[ext] and r.file_exists(row[4]))
    row.track=tracks[row[3]]
    assert(row.track or (stems and r.InsertTrackInProject and row[3]:match("^new:[1-8]$")))
    for k=5,10 do row[k]=number(row[k]) end
    if row[11] then row[11]=number(row[11]) end
    if row[12] then row[12]=number(row[12]) end
    -- Reverse is baked into rendered files. B_REVERSE is not a writable take field.
    assert(not row[13] or number(row[13])==0)
    if row[14] then row[14]=number(row[14]) end
    assert(row[6]>row[8] and row[10]<=(row.track and r.GetMediaTrackInfo_Value(row.track,"I_NCHAN") or 2))
  end
end

local function insert(project,rows)
  local answers={}
  local item
  local rate = r.GetSetProjectInfo(project,"PROJECT_SRATE",0,false)
  if r.GetSetProjectInfo(project,"PROJECT_SRATE_USE",0,false) == 0 then
    local ok, deviceRate = r.GetAudioDeviceInfo("SRATE")
    rate = ok and tonumber(deviceRate) or 0
  end
  for i=2,#rows do
    local row=rows[i]
    local src=assert(r.PCM_Source_CreateFromFile(row[4]))
    row.unowned=src
    assert(r.GetMediaSourceSampleRate(src)==row[9] and r.GetMediaSourceNumChannels(src)==row[10])
    local duration,quarters=r.GetMediaSourceLength(src)
    assert(not quarters and row[6]+row[7]<=duration+1/row[9])
  end
  local ok=pcall(function()
    -- All sources have passed validation. Append missing lanes in the same undo block.
    local created={}
    for i=2,#rows do
      local row=rows[i]
      if not row.track then
        local key=row[3]
        if not created[key] then
          local index=r.CountTracks(project)
          r.InsertTrackInProject(project,index,0)
          created[key]=assert(r.GetTrack(project,index))
          answers[#answers+1]=line("created",key,r.GetTrackGUID(created[key]))
        end
        row.track=created[key]
      end
      if i==2 or rows[1][5]~="takes" then
        item=assert(r.AddMediaItemToTrack(row.track))
        assert(r.SetMediaItemInfo_Value(item,"D_POSITION",row[5]))
        assert(r.SetMediaItemInfo_Value(item,"D_LENGTH",row[6]))
        assert(r.SetMediaItemInfo_Value(item,"D_SNAPOFFSET",row[8]))
        assert(r.SetMediaItemInfo_Value(item,"B_LOOPSRC",0))
        -- REAPER can give new items 10 ms fades, longer than some entire transients.
        assert(r.SetMediaItemInfo_Value(item,"D_FADEINLEN",0))
        assert(r.SetMediaItemInfo_Value(item,"D_FADEOUTLEN",0))
      end
      local take=assert(r.AddTakeToMediaItem(item))
      assert(r.SetMediaItemTake_Source(take,row.unowned))
      row.unowned=nil
      assert(r.SetMediaItemTakeInfo_Value(take,"D_PLAYRATE",1))
      if row[11] then assert(r.SetMediaItemTakeInfo_Value(take,"D_PLAYRATE",row[11])) end
      if row[12] then assert(r.SetMediaItemTakeInfo_Value(take,"D_VOL",10^(row[12]/20))) end
      if row[14] then assert(r.SetMediaItemTakeInfo_Value(take,"D_PAN",row[14])) end
      -- At resampler block boundaries REAPER 7.56 can round an exact source
      -- frame down by one. Keep nonzero offsets just inside the intended frame
      -- (1 ps = 0.000000096 frames at 96 kHz). Do not move the item or snap.
      local offset = row[7]
      if offset > 0 and rate > 0 and rate ~= row[9] then offset = offset + 1e-12 end
      assert(r.SetMediaItemTakeInfo_Value(take,"D_STARTOFFS",offset))
      local filename = assert(row[4]:match("[^/\\]+$"))
      assert(r.GetSetMediaItemTakeInfo_String(take,"P_NAME",filename,true))
      local _,guid=r.GetSetMediaItemTakeInfo_String(take,"GUID","",false)
      local path=r.GetMediaSourceFileName(r.GetMediaItemTake_Source(take))
      local function normalized(s) return s:gsub("\\","/"):lower() end
      answers[#answers+1]=line("placed",row[2],r.GetTrackGUID(r.GetMediaItemTrack(item)),itemID(item),guid,
        r.GetMediaItemInfo_Value(item,"D_POSITION"),r.GetMediaItemInfo_Value(item,"D_LENGTH"),
        r.GetMediaItemTakeInfo_Value(take,"D_STARTOFFS"),r.GetMediaItemInfo_Value(item,"D_SNAPOFFSET"),
        normalized(path)==normalized(row[4]) and 1 or 0)
    end
  end)
  if not ok then return line("partial","Insertion incomplete. Inspect the project and use Undo.")..table.concat(answers) end
  return line("success","Inserted")..table.concat(answers)
end

local function selected_items(project)
  local found={}
  for i=0,r.CountSelectedMediaItems(project)-1 do
    local item=r.GetSelectedMediaItem(project,i)
    local take=r.GetActiveTake and r.GetActiveTake(item) or nil
    found[itemID(item)]={item=item,take=take,take_id=take and select(2,r.GetSetMediaItemTakeInfo_String(take,"GUID","",false)) or ""}
  end
  return found
end

local function validate_replace(project,rows)
  local found=selected_items(project)
  assert(#rows>=2 and #rows<=101)
  for i=2,#rows do
    local row=rows[i]
    assert(#row>=14 and row[1]=="replace_item" and #row[3]>0)
    local target=assert(found[row[3]])
    assert(target.take and (row[4]=="" or row[4]==target.take_id))
    local ext=row[5]:lower():match("%.([%w]+)$")
    assert(({wav=true,flac=true,mp3=true,aiff=true,aif=true})[ext] and r.file_exists(row[5]))
    row.target=target.item
    row.take=target.take
    for k=6,13 do row[k]=number(row[k]) end
    assert(row[13]==0)
    row.boundary=rows[i][14] or "preserve"
    local src=assert(r.PCM_Source_CreateFromFile(row[5]))
    row.unowned=src
    assert(r.GetMediaSourceSampleRate(src)==row[9] and r.GetMediaSourceNumChannels(src)==row[10])
    local duration,quarters=r.GetMediaSourceLength(src)
    assert(not quarters and row[6]+row[7]<=duration+1/row[9])
  end
end

local function replace_items(project,rows)
  local answers={}
  local ok=pcall(function()
    for i=2,#rows do
      local row=rows[i]
      assert(r.SetMediaItemTake_Source(row.take,row.unowned))
      row.unowned=nil
      assert(r.SetMediaItemTakeInfo_Value(row.take,"D_STARTOFFS",row[6]))
      assert(r.SetMediaItemTakeInfo_Value(row.take,"D_PLAYRATE",row[11]))
      assert(r.SetMediaItemTakeInfo_Value(row.take,"D_VOL",10^(row[12]/20)))
      if row.boundary=="trim" or row.boundary=="pad" then
        assert(r.SetMediaItemInfo_Value(row.target,"D_LENGTH",row[8]))
      end
      if row.boundary=="pad" then
        assert(r.SetMediaItemInfo_Value(row.target,"B_LOOPSRC",0))
      end
      answers[#answers+1]=line("replaced",row[2],row[3],row[4],
        r.GetMediaItemInfo_Value(row.target,"D_POSITION"),r.GetMediaItemInfo_Value(row.target,"D_LENGTH"),
        r.GetMediaItemTakeInfo_Value(row.take,"D_STARTOFFS"),1)
    end
  end)
  if not ok then return line("partial","Replacement incomplete. Inspect the project and use Undo.")..table.concat(answers) end
  return line("success","Replaced")..table.concat(answers)
end

local function process(rows)
  local head=rows[1]
  if number(head[2])<os.time() then return line("rejected","Request expired") end
  local project,name=active()
  if head[1]=="context" then return snapshot(project,name) end
  if head[1]~="commit" or head[3]~=projectID or number(head[4])~=r.GetProjectStateChangeCount(project) then
    return line("rejected","Project changed")
  end
  if head[5]=="replace" then
    validate_replace(project,rows)
    r.Undo_BeginBlock2(project)
    local ok,result=pcall(replace_items,project,rows)
    r.Undo_EndBlock2(project,"SoundExplorer - replace sources",-1)
    for i=2,#rows do
      if rows[i].unowned then r.PCM_Source_Destroy(rows[i].unowned) end
    end
    r.UpdateArrange()
    if ok then return result end
    return line("rejected","Replacement source unavailable or changed")
  end
  validate(project,rows)
  r.Undo_BeginBlock2(project)
  local ok,result=pcall(insert,project,rows)
  r.Undo_EndBlock2(project,"SoundExplorer - insert clips",-1)
  for i=2,#rows do
    if rows[i].unowned then r.PCM_Source_Destroy(rows[i].unowned) end
  end
  r.UpdateArrange()
  if ok then return result end
  return line("rejected","Source unavailable or changed")
end

local function poll()
  active()
  r.EnumerateFiles(root,-1)
  local i=0
  while true do
    local name=r.EnumerateFiles(root,i)
    if not name then return end
    local key=name:match("^(plan_%x+)%.req$") or name:match("^(read_%x+)%.req$")
    if key then
      local base=root.."/"..key
      if os.rename(base..".req",base..".working") then
        local input=io.open(base..".working","rb")
        if not input then return end
        local text=input:read(512*1024) or ""
        local extra=input:read(1)
        input:close()
        local ok,result=pcall(function()
          assert(not extra and not r.file_exists(base..".res"))
          return process(decode(text))
        end)
        local output=io.open(base..".reply","wb")
        if output then
          output:write(ok and result or line("rejected","Invalid or unavailable target"))
          output:close()
          os.rename(base..".reply",base..".res")
        end
        os.remove(base..".working")
        return
      end
    end
    i=i+1
  end
end
local next_poll=0
local function run()
  local now=r.time_precise()
  if now>=next_poll then
    next_poll=now+0.12
    poll()
  end
  r.defer(run)
end
run()
