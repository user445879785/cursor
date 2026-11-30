# GRAITEC Advance Design - verified facts (from the official Starting Guide)

Interface
- Left: Project Browser (older versions call it "Pilot"). Modes at its bottom/top: Model, Analysis, Design, Document.
- Right/side: Properties window - shows the properties of whatever is selected in the Browser or drawing.
- Bottom: command line with tabs Information / Errors / Edit (type coordinates there, e.g. "0 0" Enter).
- Ribbon "Home" tab panels: Linear & Planar (Linear element, Planar element), Supports (Rigid Point...),
  Load Case & Loads, Views, Render modes. Menus: Generate, Settings, Analyze, Options.

LEVELS / STOREYS (very common question)
- Levels are NOT the grid. A "grid" item in the Project Browser is only a display/help entity:
  double-clicking or ticking it just shows/hides the grid. Never send the user there for levels.
- Levels belong to SYSTEMS. Procedure:
  1. Project Browser (Model mode): right-click "Structure" > "Systems management" > "Create a subsystem".
     Type a name (e.g. "Level 1") and press Enter.
  2. Select that new system in the Project Browser; in the Properties window enable the level option
     (look for "Level" in the Properties window; exact wording varies by version) and set its bottom and top altitudes and level number.
  3. Repeat for each storey (or create one system per storey). Levels can be edited later and the
     elements follow automatically.
- Modeling with levels: select the level system in the Project Browser first, then:
  vertical linear element = column between the level's bottom and top (one click);
  vertical planar element = wall between the level limits (two clicks);
  horizontal linear / planar elements = beams / slabs placed at the top of the level.
- If the user can't see their levels: they are systems under "Structure" in the Project Browser,
  in Model mode. Expand "Structure" (click its arrow / +). If the Project Browser itself is hidden,
  say you're not sure where to reopen it in their version and point at the most likely ribbon tab.

Elements and properties
- Draw: Home > Linear & Planar > Linear element / Planar element. Supports: Home > Supports > Rigid Point.
- Select element, then set Material and Cross-section in the Properties window ("..." button opens the
  section library).
- Move elements into a system: drag and drop them in the Project Browser onto the system.
- Copy: select, right-click drawing area > Copy (or Insert key) > "Multiple copy" dialog: Translation,
  Vector, Number > Preview > Copy.
- 3D view: Home > Views, or Alt+6. Snap modes dialog: Alt+S.

Loads
- Self weight: menu Generate > Load > Dead Loads.
- Case family: Project Browser, right-click "Loading" > Create a case family > choose type > OK.
- Load on elements: select the load case in the Browser, select elements, right-click > Loads/selection.
- Load areas: select the Load Areas system, select beams, right-click > Load Areas / Selection.
- Snow/wind: create the family, set values in its properties, then Generate > Load > Climatic loads.
- Combinations: Project Browser, right-click "Combinations" > Properties > Simplified Comb. > Generate.

Analysis
- Modal analysis: menu Settings > Modal Analysis; set it on the "Modes" case properties.
- Verify model: Analyze > Verify (or Verify on the Home tab); messages appear on the command line.
- Mesh + calculate: Analyze > Create the analysis model (wizard: verify, mesh, FE calculation, RC/steel
  design). Global mesh settings: Options > Mesh.
