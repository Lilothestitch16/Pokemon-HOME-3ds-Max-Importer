/*
    Pokemon HOME  .unity3d  Importer  -  3ds Max 2011 ... 2020 (and newer)
    ----------------------------------------------------------------------
    Run this file (MAXScript > Run Script) and keep
        home_unity_convert.py
    in the SAME folder.

    How it works (so it also works on Max versions without Python 3):
      1. a normal Python 3 (outside Max, with UnityPy + numpy) reads the .unity3d
         bundles and writes a neutral scene file + textures to a temp folder;
      2. this script (pure MAXScript, no Python / pymxs needed inside Max) reads
         that file and builds meshes, skeleton, skin, materials, UV layers and
         animation natively.

    Setup: install Python 3.8+ from python.org, then press "Install UnityPy".
*/
(
    global HOMEImp_ScriptDir = getFilenamePath (getThisScriptFilename())
    global HOMEImp_Ini = HOMEImp_ScriptDir + "HOME_Importer.ini"
    global rolHOMEImp
    global homeJ, homeJB, homeJList, homeReadText, homeRunPy, homePickFiles
    global hI, hS, hM, homeMkBmp, homeSkin, homeSkinTry, homeNormals, homeNormalsTry, homeBuildScene
    global rolHOMELog
    try (destroyDialog rolHOMEImp) catch ()

    -- ===================== small helpers =====================
    fn homeJ s =
    (
        s = substituteString s "\\" "/"
        s = substituteString s "\"" "\\\""
        "\"" + s + "\""
    )
    fn homeJB b = (if b then "true" else "false")
    fn homeJList arr =
    (
        local o = "["
        for i = 1 to arr.count do (o += (homeJ arr[i]); if i < arr.count do o += ",")
        o + "]"
    )
    fn homeReadText file =
    (
        local s = ""
        if doesFileExist file do
        (
            local fh = openFile file
            if fh != undefined do
            (
                while not (eof fh) do s += (readLine fh) + "\r\n"
                close fh
            )
        )
        s
    )
    fn homePickFiles =
    (
        local res = #()
        try
        (
            local dlg = dotNetObject "System.Windows.Forms.OpenFileDialog"
            dlg.Multiselect = true
            dlg.Title = "Select Pokemon HOME .unity3d bundles (model + dependencies / animations)"
            dlg.Filter = "Unity bundles (*.unity3d)|*.unity3d|All files (*.*)|*.*"
            if dlg.ShowDialog() == (dotNetClass "System.Windows.Forms.DialogResult").OK do
                for fn_ in dlg.FileNames do append res fn_
        )
        catch
        (
            local one = getOpenFileName caption:"Select a .unity3d bundle" types:"Unity bundles (*.unity3d)|*.unity3d|All (*.*)|*.*"
            if one != undefined do append res one
        )
        res
    )
    -- runs "<python> <args>" through a .bat so paths with spaces work; output goes to logFile
    fn homeRunPy pyExe args logFile =
    (
        local bat = (getFilenamePath logFile) + "run.bat"
        local py = pyExe
        if doesFileExist pyExe do py = "\"" + pyExe + "\""
        local fh = createFile bat
        format "@echo off\r\n" to:fh
        format "% % > \"%\" 2>&1\r\n" py args logFile to:fh
        close fh
        HiddenDOSCommand ("\"" + bat + "\"")
    )

    -- ===================== scene file reading =====================
    fn hI fh = (readLong fh #signed)
    fn hS fh = (readString fh)
    fn hM fh =
    (
        local v = #()
        for i = 1 to 12 do append v (readFloat fh)
        matrix3 [v[1],v[2],v[3]] [v[4],v[5],v[6]] [v[7],v[8],v[9]] [v[10],v[11],v[12]]
    )
    fn homeMkBmp blk =
    (
        local b = undefined
        if doesFileExist blk[1] do
        (
            b = Bitmaptexture filename:blk[1]
            try
            (
                b.coords.U_Tiling = blk[2]
                b.coords.V_Tiling = blk[3]
                b.coords.U_Offset = blk[4]
                b.coords.V_Offset = blk[5]
                b.coords.mapChannel = blk[6]
            ) catch ()
        )
        b
    )
    -- Rigging. A Skin modifier only has vertex data once it has bones AND the stack has been
    -- re-evaluated, so the order is: add modifier -> add bones -> force evaluation -> check the
    -- vertex count -> assign weights -> verify.  Returns "" on success, otherwise the error text
    -- (the Skin modifier is removed again on failure so a retry starts clean).
    -- variant 1: bones added with one update at the end;  variant 2: update after every bone
    -- and the vertex sub-object level switched on.
    fn homeSkinTry m boneNodes weights variant =
    (
        local msg = ""
        local sk = Skin()
        try
        (
            select m
            max modify mode
            addModifier m sk
            modPanel.setCurrentObject sk
            if variant == 2 do (try (subObjectLevel = 1) catch ())
            completeRedraw()
            for i = 1 to boneNodes.count do
            (
                local upd = 1
                if variant == 1 and i < boneNodes.count do upd = 0
                skinOps.addBone sk boneNodes[i] upd
            )
            try (windows.processPostedMessages()) catch ()
            completeRedraw()
            local nvs = skinOps.GetNumberVertices sk
            local tries = 0
            while nvs < weights.count and tries < 6 do
            (
                try (windows.processPostedMessages()) catch ()
                completeRedraw()
                nvs = skinOps.GetNumberVertices sk
                tries += 1
            )
            if nvs < weights.count do
                throw ("Skin sees " + (nvs as string) + " vertices after adding " + (boneNodes.count as string) + " bones, the mesh has " + (weights.count as string))
            for v = 1 to weights.count do
                skinOps.ReplaceVertexWeights sk v weights[v][1] weights[v][2]
            if (skinOps.GetVertexWeightCount sk 1) < 1 do throw "vertex 1 has no weights after assignment"
            try (subObjectLevel = 0) catch ()
        )
        catch (msg = getCurrentException())
        if msg != "" do (try (deleteModifier m sk) catch ())
        msg
    )
    fn homeSkin m boneNodes weights =
    (
        local res = ""
        local r1 = homeSkinTry m boneNodes weights 1
        if r1 != "" do
        (
            local r2 = homeSkinTry m boneNodes weights 2
            if r2 != "" do res = "[variant 1] " + r1 + "  [variant 2] " + r2
        )
        res
    )

    -- One attempt at importing per-vertex normals through an Edit Normals modifier.
    -- style 1: SetNormal + SetNormalExplicit <id> explicit:true
    -- style 2: MakeExplicit (all normals) first, then SetNormal
    -- style 3: SetNormal only
    -- useNode: pass node:<mesh> to every call (some versions need it, some reject it)
    -- All-or-nothing: the result is verified on sampled corners, and on ANY problem the
    -- modifier is removed again so the mesh keeps clean split-edge smoothing.
    -- Returns "" on success, otherwise the error text.
    fn homeNormalsTry m nrm fcs useNode style =
    (
        local msg = ""
        local en = Edit_Normals()
        try
        (
            select m
            max modify mode
            addModifier m en
            modPanel.setCurrentObject en
            completeRedraw()                    -- the modifier must be evaluated before its normal IDs exist
            local nF = fcs.count
            if style == 2 do
            (
                if useNode then
                (
                    local nn = en.GetNumNormals node:m
                    en.MakeExplicit selection:#{1..nn} node:m
                )
                else
                (
                    local nn2 = en.GetNumNormals()
                    en.MakeExplicit selection:#{1..nn2}
                )
            )
            for i = 1 to nF do
            (
                local fv = fcs[i]
                for k = 1 to 3 do
                (
                    local vi = (fv[k] as integer)
                    if useNode then
                    (
                        local nid = en.GetNormalID i k node:m
                        en.SetNormal nid nrm[vi] node:m
                        if style == 1 do en.SetNormalExplicit nid explicit:true node:m
                    )
                    else
                    (
                        local nid2 = en.GetNormalID i k
                        en.SetNormal nid2 nrm[vi]
                        if style == 1 do en.SetNormalExplicit nid2 explicit:true
                    )
                )
            )
            -- verify ~30 evenly spaced faces (all three corners)
            local stp = nF / 30
            if stp < 1 do stp = 1
            local bad = 0
            local checked = 0
            for i = 1 to nF by stp do
            (
                local fv2 = fcs[i]
                for k = 1 to 3 do
                (
                    local vi2 = (fv2[k] as integer)
                    local bk = [0,0,0]
                    if useNode then bk = en.GetNormal (en.GetNormalID i k node:m) node:m
                    else bk = en.GetNormal (en.GetNormalID i k)
                    checked += 1
                    if (distance bk nrm[vi2]) > 0.02 do bad += 1
                )
            )
            if bad > 0 do msg = (bad as string) + " of " + (checked as string) + " sampled normals did not stick"
        )
        catch (msg = getCurrentException())
        if msg != "" do (try (deleteModifier m en) catch ())
        msg
    )
    -- tries every style, with and without node:, until one verifies; returns "" on success
    fn homeNormals m nrm fcs =
    (
        local done = false
        local report = ""
        for st = 1 to 3 while not done do
        (
            for un = 1 to 2 while not done do
            (
                local r = homeNormalsTry m nrm fcs (un == 1) st
                if r == "" then done = true
                else report += "[style " + (st as string) + (if un == 1 then " node" else " no-node") + "] " + r + "  "
            )
        )
        if done then "" else report
    )

    fn homeBuildScene path bStyle smoothAng doSkin nrmMode =
    (
        local fh = fopen path "rb"
        local summary = ""
        if fh == undefined then summary = "Could not open " + path
        else
        (
            max create mode
            local ver = hI fh
            -- ---- nodes ----
            local nN = hI fh
            local nName = #()
            local nPar = #()
            local nKind = #()
            local nLen = #()
            local nWid = #()
            local nM = #()
            local nObj = #()
            for i = 1 to nN do
            (
                append nName (hS fh)
                append nPar ((hI fh) + 1)
                append nKind (hI fh)
                append nLen (readFloat fh)
                append nWid (readFloat fh)
                append nM (hM fh)
            )
            for i = 1 to nN do
            (
                local o = undefined
                if nKind[i] == 0 then
                    o = Dummy boxsize:[nLen[i] * 0.5, nLen[i] * 0.5, nLen[i] * 0.5]
                else if nKind[i] == 1 then
                (
                    if bStyle == 2 then
                        o = Point cross:false box:false axisTripod:true size:(nWid[i] * 2.0)
                    else
                    (
                        o = BoneSys.createBone [0,0,0] [nLen[i],0,0] [0,0,1]
                        try (o.width = nWid[i]; o.height = nWid[i]) catch ()
                        try (o.boneAutoAlign = false) catch ()
                        try (o.boneFreezeLength = true) catch ()
                    )
                )
                else
                    o = Point cross:true box:false size:(nWid[i] * 2.0)
                o.name = nName[i]
                o.transform = nM[i]
                append nObj o
            )
            for i = 1 to nN do
                if nPar[i] > 0 do nObj[i].parent = nObj[nPar[i]]

            -- ---- materials ----
            local nMt = hI fh
            local matObjs = #()
            for i = 1 to nMt do
            (
                local mName = hS fh
                local mTwo = readByte fh #unsigned
                local mHasC = readByte fh #unsigned
                local cr = readFloat fh
                local cg = readFloat fh
                local cb = readFloat fh
                local blks = #()
                for b = 1 to 3 do
                (
                    local tp = hS fh
                    if tp == "" then append blks undefined
                    else
                    (
                        local t1 = readFloat fh
                        local t2 = readFloat fh
                        local t3 = readFloat fh
                        local t4 = readFloat fh
                        local tch = hI fh
                        append blks #(tp, t1, t2, t3, t4, tch)
                    )
                )
                local mt = StandardMaterial name:mName
                if mTwo == 1 do mt.twoSided = true
                if mHasC == 1 do mt.diffuse = (color (cr * 255) (cg * 255) (cb * 255))
                if blks[1] != undefined do
                (
                    local b1 = homeMkBmp blks[1]
                    if b1 != undefined do
                    (
                        mt.diffuseMap = b1
                        if blks[2] != undefined do
                        (
                            local b2 = homeMkBmp blks[2]
                            if b2 != undefined do
                            (
                                try
                                (
                                    local ct = CompositeTexturemap()
                                    ct.mapList = #(b1, b2)
                                    mt.diffuseMap = ct
                                ) catch ()
                            )
                        )
                    )
                )
                if blks[3] != undefined do
                (
                    local b3 = homeMkBmp blks[3]
                    if b3 != undefined do mt.selfIllumMap = b3
                )
                try (mt.showInViewport = true) catch ()
                append matObjs mt
            )

            -- ---- meshes ----
            local nMesh = hI fh
            local made = 0
            local pending = #()
            local errs = #()
            for mi = 1 to nMesh do
            (
                local mName = hS fh
                local mPar = (hI fh) + 1
                local mW = hM fh
                local nV = hI fh
                local verts = #()
                for v = 1 to nV do
                (
                    local vx = readFloat fh
                    local vy = readFloat fh
                    local vz = readFloat fh
                    append verts [vx, vy, vz]
                )
                local nF = hI fh
                local faces = #()
                for k = 1 to nF do
                (
                    local fa = hI fh
                    local fb = hI fh
                    local fc = hI fh
                    append faces [fa, fb, fc]
                )
                local mids = #()
                for k = 1 to nF do append mids (hI fh)
                local pm = #()
                local nPm = hI fh
                for k = 1 to nPm do append pm (hI fh)
                local chans = #()
                local nCh = hI fh
                for ci = 1 to nCh do
                (
                    local chNo = hI fh
                    local nMv = hI fh
                    local mv = #()
                    for k = 1 to nMv do
                    (
                        local ux = readFloat fh
                        local uy = readFloat fh
                        local uz = readFloat fh
                        append mv [ux, uy, uz]
                    )
                    local mf = #()
                    for k = 1 to nF do
                    (
                        local ma = hI fh
                        local mb = hI fh
                        local mc = hI fh
                        append mf [ma, mb, mc]
                    )
                    append chans #(chNo, mv, mf)
                )
                local nrm = #()
                local hasNrm = hI fh
                if hasNrm == 1 do
                    for v = 1 to nV do
                    (
                        local nx = readFloat fh
                        local ny = readFloat fh
                        local nz = readFloat fh
                        append nrm [nx, ny, nz]
                    )
                local nSB = hI fh
                local sBones = #()
                local sW = #()
                if nSB > 0 do
                (
                    for k = 1 to nSB do append sBones ((hI fh) + 1)
                    for v = 1 to nV do
                    (
                        local cnt = readByte fh #unsigned
                        local wi = #()
                        local ww = #()
                        for k = 1 to cnt do
                        (
                            append wi (hI fh)
                            append ww (readFloat fh)
                        )
                        append sW #(wi, ww)
                    )
                )

                if nF > 0 do
                (
                    try
                    (
                        local msh = mesh vertices:verts faces:faces materialIDs:mids
                        msh.name = mName
                        for ci = 1 to chans.count do
                        (
                            local chNo2 = chans[ci][1]
                            local mv2 = chans[ci][2]
                            local mf2 = chans[ci][3]
                            meshop.setMapSupport msh chNo2 true
                            meshop.setNumMapVerts msh chNo2 mv2.count
                            meshop.setNumMapFaces msh chNo2 mf2.count
                            for k = 1 to mv2.count do meshop.setMapVert msh chNo2 k mv2[k]
                            for k = 1 to mf2.count do meshop.setMapFace msh chNo2 k mf2[k]
                        )
                        if pm.count == 1 then
                        (
                            if pm[1] > 0 do msh.material = matObjs[pm[1]]
                        )
                        else if pm.count > 1 do
                        (
                            local mm = Multimaterial numsubs:pm.count name:(mName + "_multi")
                            for k = 1 to pm.count do
                                if pm[k] > 0 do mm.materialList[k] = matObjs[pm[k]]
                            msh.material = mm
                        )
                        if nrmMode == 1 then
                        (
                            try (meshop.autoSmooth msh #all (degToRad smoothAng)) catch ()
                        )
                        else
                        (
                            -- one smoothing group: Max shades every (already split) vertex smoothly,
                            -- so the hard edges are exactly the ones present in the game mesh
                            for k = 1 to nF do setFaceSmoothGroup msh k 1
                        )
                        update msh
                        msh.transform = mW
                        if mPar > 0 do msh.parent = nObj[mPar]
                        local bn = #()
                        if doSkin and nSB > 0 do
                            for k = 1 to nSB do append bn nObj[sBones[k]]
                        append pending #(msh, bn, sW, nrm, mName, faces)
                        made += 1
                    )
                    catch (append errs ("mesh " + mName + ": " + (getCurrentException())))
                )
            )

            -- ---- second pass: normals, then skin.  Final stack (bottom -> top): Editable Mesh, Edit Normals, Skin.
            --      A failure here can never lose a mesh. ----
            local skinned = 0
            local normalsOk = 0
            for pi = 1 to pending.count do
            (
                local pe = pending[pi]
                local nrmDone = false
                if nrmMode == 3 do
                (
                    if pe[4].count == 0 then
                        append errs ("normals " + pe[5] + ": none stored in the scene file, split-edge smoothing used")
                    else
                    (
                        local nmsg = homeNormals pe[1] pe[4] pe[6]
                        if nmsg == "" then (normalsOk += 1; nrmDone = true)
                        else append errs ("normals " + pe[5] + ": " + nmsg + " (split-edge smoothing kept)")
                    )
                )
                if pe[2].count > 0 do
                (
                    local smsg = homeSkin pe[1] pe[2] pe[3]
                    if smsg == "" then
                    (
                        skinned += 1
                        -- make sure Skin really is the top modifier (index 1 = top of the stack)
                        try
                        (
                            if (classOf pe[1].modifiers[1]) != Skin do
                                append errs ("stack order: Skin is not on top for " + pe[5])
                        ) catch ()
                    )
                    else append errs ("skin " + pe[5] + ": " + smsg)
                )
            )
            max create mode

            -- ---- animation ----
            local nClip = hI fh
            local cursor = 0
            local fpsSet = false
            for ci = 1 to nClip do
            (
                local cName = hS fh
                local cFps = readFloat fh
                local nFr = hI fh
                local nAn = hI fh
                local anIdx = #()
                local anData = #()
                for k = 1 to nAn do
                (
                    append anIdx ((hI fh) + 1)
                    local arr = #()
                    for q = 1 to (nFr * 12) do append arr (readFloat fh)
                    append anData arr
                )
                if not fpsSet do (frameRate = (cFps + 0.5) as integer; fpsSet = true)
                try (setDefaultTangentType #linear #linear) catch ()
                animate on
                (
                    for fr = 0 to (nFr - 1) do
                    (
                        local tm = (cursor + fr) * 1f
                        at time tm
                        (
                            for k = 1 to anIdx.count do
                            (
                                local d = anData[k]
                                local o12 = fr * 12
                                nObj[anIdx[k]].transform = (matrix3 [d[o12+1],d[o12+2],d[o12+3]] [d[o12+4],d[o12+5],d[o12+6]] [d[o12+7],d[o12+8],d[o12+9]] [d[o12+10],d[o12+11],d[o12+12]])
                            )
                        )
                    )
                )
                cursor += nFr
            )
            if nClip > 0 do animationRange = interval 0f ((cursor - 1) * 1f)
            sliderTime = 0f
            fclose fh
            summary = "Built " + (nN as string) + " nodes, " + (nMt as string) + " materials, " + (made as string) + " of " + (nMesh as string) + " mesh object(s), " + (skinned as string) + " skinned, " + (if nrmMode == 3 then (normalsOk as string) + " with imported normals, " else "") + (nClip as string) + " clip(s)."
            for e in errs do summary += "\r\n! " + e
        )
        summary
    )

    rollout rolHOMELog "HOME Importer - report" width:660
    (
        edittext edRep "" height:380 width:640 readOnly:true
        button btnClose "Close" width:100
        on btnClose pressed do destroyDialog rolHOMELog
    )

    -- ===================== user interface =====================
    rollout rolHOMEImp "Pokemon HOME .unity3d Importer" width:410
    (
        local files = #()
        local clipNames = #()
        local runDir = (getDir #temp) + "\\HOME_Importer_run\\"

        group "0. Python 3 (outside Max, needs UnityPy)"
        (
            edittext edPy "" fieldWidth:260 across:3
            button btnPy "..." width:28
            button btnChk "Test" width:50
            button btnInst "Install UnityPy" width:120 align:#left
        )
        group "1. Bundles"
        (
            listbox lbFiles "" height:6
            button btnAdd "Add..." width:80 across:3
            button btnRem "Remove" width:80
            button btnClr "Clear" width:80
            label lblDep "Dependency folder (mesh/texture bundles, optional):" align:#left
            edittext edDep "" fieldWidth:300 across:2
            button btnDep "..." width:30
        )
        group "2. Import"
        (
            checkbox chkMesh "Meshes" checked:true across:3
            checkbox chkSkel "Skeleton" checked:true
            checkbox chkSkin "Skin weights" checked:true
            checkbox chkMat  "Materials" checked:true across:2
            checkbox chkVC   "Vertex colors" checked:true
            dropdownlist ddUV "UV layers:" items:#("Split - one map channel per layer", "Merge - one channel (layer per material)") width:260 align:#left
            dropdownlist ddSplit "Split object by:" items:#("None (one object per mesh)", "Material", "Triangle set (submesh)") width:260 align:#left
            dropdownlist ddNrm "Normals:" items:#("Auto-smooth by angle", "Mesh normals - split edges only (robust)", "Mesh normals - exact, Edit Normals modifier") width:300 align:#left selection:3
            spinner spnSmooth "Auto-smooth angle (mode 1):" range:[0,180,45] type:#float fieldWidth:45 align:#left
            dropdownlist ddBone "Bone display:" items:#("Max Bones", "Point helpers (axis tripod)") width:200 align:#left
            checkbox chkNodeBones "Root + UV-animation nodes (CusAnimMat_*) as bones" checked:true
        )
        group "3. Scale"
        (
            spinner spnScale "Scale:" range:[0.0001,1000000,100.0] type:#float fieldWidth:70 align:#left
            label lblScale "Unity unit = 1 m.  100 = cm,  1000 = mm,  39.37 = inches" align:#left
        )
        group "4. Textures"
        (
            checkbox chkTex "Extract textures to folder" checked:true
            edittext edTex "" fieldWidth:300 across:2
            button btnTex "..." width:30
            checkbox chkAllTex "Extract every texture found in the loaded bundles" checked:true
            dropdownlist ddFmt "Format:" items:#("png", "tga") width:100 align:#left
            checkbox chkST "Apply Unity tiling/offset to bitmaps (shader-specific)" checked:false
            checkbox chkFix "Fix half textures (bake mirroring: Body + Eye)" checked:false
            checkbox chkMerge "Merge eye layers into one texture" checked:false
            spinner spnEyeU "Eye UV shift (U):" range:[-4,4,0.25] type:#float scale:0.05 fieldWidth:60 align:#left
            label lblEyeU "Used with Fix half textures; moves only the eye meshes' UVs (0 = off)" align:#left
        )
        group "5. Animation"
        (
            checkbox chkAnim "Import animation" checked:false
            dropdownlist ddClip "Clip:" items:#("(press Scan)") width:300 align:#left
            button btnScan "Scan clips in loaded bundles" width:200
        )
        button btnGo "IMPORT" width:390 height:34
        edittext edLog "" height:110 readOnly:true width:390

        fn buildOpts modeStr =
        (
            local clipSel = ""
            if chkAnim.checked and ddClip.selection == 2 do clipSel = "*ALL*"
            if chkAnim.checked and ddClip.selection > 2 do clipSel = clipNames[ddClip.selection - 2]
            local deps = #()
            if edDep.text != "" do append deps edDep.text
            local splitStr = "none"
            if ddSplit.selection == 2 do splitStr = "material"
            if ddSplit.selection == 3 do splitStr = "submesh"
            local o = "{"
            o += "\"mode\":" + (homeJ modeStr) + ","
            o += "\"out_dir\":" + (homeJ runDir) + ","
            o += "\"files\":" + (homeJList files) + ","
            o += "\"dep_dirs\":" + (homeJList deps) + ","
            o += "\"scale\":" + (spnScale.value as string) + ","
            o += "\"import_meshes\":" + (homeJB chkMesh.checked) + ","
            o += "\"import_skeleton\":" + (homeJB chkSkel.checked) + ","
            o += "\"nodes_as_bones\":" + (homeJB chkNodeBones.checked) + ","
            o += "\"import_skin\":" + (homeJB chkSkin.checked) + ","
            o += "\"import_materials\":" + (homeJB chkMat.checked) + ","
            o += "\"import_anims\":" + (homeJB chkAnim.checked) + ","
            o += "\"anim_choice\":" + (homeJ clipSel) + ","
            o += "\"uv_mode\":" + (if ddUV.selection == 2 then "\"merge\"" else "\"split\"") + ","
            o += "\"split_mode\":" + (homeJ splitStr) + ","
            o += "\"vcolors\":" + (homeJB chkVC.checked) + ","
            o += "\"use_normals\":" + (homeJB (ddNrm.selection == 3)) + ","
            o += "\"extract_textures\":" + (homeJB chkTex.checked) + ","
            o += "\"tex_dir\":" + (homeJ edTex.text) + ","
            o += "\"apply_st\":" + (homeJB chkST.checked) + ","
            o += "\"all_textures\":" + (homeJB chkAllTex.checked) + ","
            o += "\"fix_textures\":" + (homeJB chkFix.checked) + ","
            o += "\"fix_eye_uv_shift\":" + (spnEyeU.value as string) + ","
            o += "\"merge_eye_layers\":" + (homeJB chkMerge.checked) + ","
            o += "\"tex_fmt\":" + (homeJ ddFmt.selected)
            o += "}"
            o
        )
        fn pyScript = (HOMEImp_ScriptDir + "home_unity_convert.py")
        fn prepRun =
        (
            makeDir runDir all:true
            for nm in #("done.txt", "log.txt", "scene.hsc", "clips.txt", "py.txt") do
                if doesFileExist (runDir + nm) do deleteFile (runDir + nm)
        )
        -- writes options.json, runs the converter, returns true when it reported success
        fn runConverter modeStr =
        (
            prepRun()
            local fh = createFile (runDir + "options.json")
            format "%" (buildOpts modeStr) to:fh
            close fh
            homeRunPy edPy.text ("\"" + (pyScript()) + "\" \"" + runDir + "options.json\"") (runDir + "py.txt")
            local ok = false
            if doesFileExist (runDir + "done.txt") do ok = ((trimRight (homeReadText (runDir + "done.txt"))) == "ok")
            ok
        )
        fn lastLog =
        (
            local t = homeReadText (runDir + "log.txt")
            if t == "" do t = homeReadText (runDir + "py.txt")
            t
        )
        fn refreshList = (lbFiles.items = for f in files collect (filenameFromPath f))

        on btnPy pressed do
        (
            local p = getOpenFileName caption:"python.exe (Python 3.8+)" types:"python.exe|python.exe|All (*.*)|*.*"
            if p != undefined do (edPy.text = p; setINISetting HOMEImp_Ini "main" "python" p)
        )
        on edPy entered txt do setINISetting HOMEImp_Ini "main" "python" txt
        on btnChk pressed do
        (
            prepRun()
            homeRunPy edPy.text ("\"" + (pyScript()) + "\" --check") (runDir + "py.txt")
            local t = homeReadText (runDir + "py.txt")
            if t == "" do t = "No output - check the Python path (use the full path to python.exe)."
            edLog.text = t
        )
        on btnInst pressed do
        (
            prepRun()
            edLog.text = "Installing UnityPy + numpy ... (can take a minute; Max waits)"
            homeRunPy edPy.text "-m pip install --upgrade UnityPy numpy" (runDir + "py.txt")
            edLog.text = homeReadText (runDir + "py.txt")
        )
        on btnAdd pressed do
        (
            for f in (homePickFiles()) do appendIfUnique files f
            refreshList()
            if edTex.text == "" and files.count > 0 do edTex.text = (getFilenamePath files[1]) + "textures"
        )
        on btnRem pressed do (if lbFiles.selection > 0 do (deleteItem files lbFiles.selection; refreshList()))
        on btnClr pressed do (files = #(); refreshList())
        on btnDep pressed do (local p = getSavePath caption:"Folder with dependency bundles"; if p != undefined do edDep.text = p)
        on btnTex pressed do (local p = getSavePath caption:"Texture output folder"; if p != undefined do edTex.text = p)
        on btnScan pressed do
        (
            if files.count == 0 then messageBox "Add at least one .unity3d file first." title:"HOME Importer"
            else
            (
                edLog.text = "Scanning ..."
                if runConverter "scan" then
                (
                    clipNames = #()
                    local items = #("(none)", "[All clips, one after another]")
                    local txt = homeReadText (runDir + "clips.txt")
                    for ln in (filterString txt "\r\n") do
                    (
                        local p = filterString ln "|"
                        if p.count >= 3 do
                        (
                            append clipNames p[1]
                            append items (p[1] + "  (" + p[2] + "s @" + p[3] + "fps)")
                        )
                    )
                    ddClip.items = items
                    ddClip.selection = (if clipNames.count > 0 then 3 else 1)
                    chkAnim.checked = (clipNames.count > 0)
                    edLog.text = (clipNames.count as string) + " clip(s) found."
                )
                else edLog.text = lastLog()
            )
        )
        on btnGo pressed do
        (
            if files.count == 0 then messageBox "Add at least one .unity3d file first." title:"HOME Importer"
            else
            (
                edLog.text = "Converting bundles ... (Max waits for Python)"
                if runConverter "convert" then
                (
                    local rep = lastLog()
                    if doesFileExist (runDir + "scene.hsc") then
                    (
                        edLog.text = rep + "\r\nBuilding scene ..."
                        local res = ""
                        try (res = homeBuildScene (runDir + "scene.hsc") ddBone.selection spnSmooth.value chkSkin.checked ddNrm.selection)
                        catch (res = "Build error: " + (getCurrentException()))
                        max create mode
                        try (max zoomext sel all) catch ()
                        completeRedraw()
                        edLog.text = res + "\r\n\r\n" + rep
                        try (destroyDialog rolHOMELog) catch ()
                        createDialog rolHOMELog 660 440
                        rolHOMELog.edRep.text = res + "\r\n\r\n" + rep
                        format "%\n" res
                        local lf = createFile (runDir + "build_log.txt")
                        format "%\r\n\r\n%" res rep to:lf
                        close lf
                    )
                    else edLog.text = rep + "\r\nNo scene was produced (nothing to import in these bundles?)."
                )
                else edLog.text = lastLog()
            )
        )
        on rolHOMEImp open do
        (
            spnScale.value = 100.0
            local p = getINISetting HOMEImp_Ini "main" "python"
            if p == "" do p = "python"
            edPy.text = p
        )
    )
    createDialog rolHOMEImp
)
