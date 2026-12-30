// SUB-867, SUB-868, SUB-1145. Keep the existing Agents surface alive as the notebook opens.
import AppKit

@MainActor
final class NotebookWorkspace: NSView, NSTableViewDataSource, NSTableViewDelegate,
  NSTextViewDelegate, NSSplitViewDelegate
{
  let agents: NSView
  let defaults: NotebookPreferences
  let modes = NSSegmentedControl(
    labels: ["Agents", "Notebook", "Split"], trackingMode: .selectOne, target: nil, action: nil)
  let split = NotebookSplit()
  let notebook = NSView()
  let notebookContent = NSView()
  let besideView = NotebookBesideStack()
  /// The days before today, under today.
  let daysView = NotebookBesideStack(isWhole: true)
  var earlier = NotebookEarlierDays()
  var writers = NotebookAuthorsView()
  /// The main page, for a page that is open beside it.
  weak var host: NotebookWorkspace?
  let inspectorHost = NSView()
  let inspectorResizeHandle = NotebookResizeHandle(label: "Resize inspector")
  let sidebarResizeHandle = NotebookResizeHandle(label: "Resize sidebar")
  let projectTree = NotebookProjectTree()
  let account = NotebookAccountPlace()
  let chrome = NotebookChrome()
  let deskStatus = NSTextField(labelWithString: "")
  lazy var treeButton = NSButton(
    image: NSImage(
      systemSymbolName: "sidebar.left",
      accessibilityDescription: "Toggle project sidebar") ?? NSImage(),
    target: self,
    action: #selector(toggleTree))
  let newThreadButton = NSButton()
  var treeEnabled = false
  var treeOverlayRequested = false
  var needsSplitApply = true
  var onModeChanged: ((NotebookMode) -> Void)?
  var onAgentsChosen: (() -> Void)?
  /// The text had the keyboard when Agents covered it.
  private var editorAwaitsKeyboard = false
  var onInspectorHidden: (() -> Void)?
  var onOpenRecent: ((NotebookRecentProject) -> Void)?
  var onTreeAction: ((String, String?) -> Void)?
  private var inspector: NSView?
  var inspectorView: NSView? { inspector }
  var lastProjectPath: String? { defaults.lastProject }
  var inspectorVisible = false
  lazy var inboxButton: NeedsYouButton = {
    let button = NeedsYouButton(title: "Needs you", target: self, action: #selector(openInbox))
    button.rest()
    return button
  }()
  lazy var captureButton = NSButton(title: "Capture", target: self, action: #selector(quickCapture))
  lazy var inspectorButton = NotebookToggleButton(title: "Inspector", target: self, action: #selector(toggleInspector))
  lazy var openButton = NotebookPlainButton(title: "Open", target: self, action: #selector(openProject))
  lazy var createButton = NotebookPlainButton(title: "New", target: self, action: #selector(createProject))
  lazy var pagesButton = NSPopUpButton(frame: .zero, pullsDown: false)
  lazy var newPageButton = NotebookPlainButton(title: "+ Page", target: self, action: #selector(newPage))
  lazy var backButton = NotebookPlainButton(title: "‹", target: self, action: #selector(goBack))
  lazy var forwardButton = NotebookPlainButton(title: "›", target: self, action: #selector(goForward))
  lazy var moreButton = NotebookPlainButton(title: "More", target: self, action: #selector(more))
  lazy var askButton = NotebookPlainButton(title: "Ask", target: self, action: #selector(ask))
  let projectTitle = NSTextField(labelWithString: "Notebook")
  let heading = NSTextField(labelWithString: "Notebook")
  let status = NSTextField(labelWithString: "")
  let search = NSSearchField()
  let table = NotebookOutlineTableView()
  let tableScroll = NotebookOutlineScrollView()
  let tabStrip = NSScrollView()
  let tabRow = NSView()
  var renderedTabs: [[String]] = []
  var selectedTabBounds = NSRect.zero
  var closingTab: String?
  var elapsedTimer: Timer?
  var draftConflict: NotebookResponse?
  let pageTable = NSTableView()
  let pageScroll = NSScrollView()
  let editor = NotebookBlockTextView()
  let editorScroll = NSScrollView()
  lazy var todayButton = NotebookPlainButton(title: "Today", target: self, action: #selector(today))
  lazy var claimsButton = NotebookPlainButton(title: "", target: self, action: #selector(showClaims))
  lazy var appendButton = NotebookPlainButton(title: "Block", target: self, action: #selector(appendAction))
  lazy var saveButton = NotebookPlainButton(title: "Save", target: self, action: #selector(save))
  lazy var promoteButton = NotebookPlainButton(title: "Question", target: self, action: #selector(promote))
  lazy var discardButton = NotebookPlainButton(title: "Discard", target: self, action: #selector(discard))

  private(set) var mode: NotebookMode = .agents
  private(set) var project: String?
  var state = NotebookViewState()
  var response: NotebookResponse? { didSet { indexBlocks(); tellOthers(); syncReferencedHighlightsAfterResponse(); askAuthors() } }
  var tasks: [String: NotebookTask] = [:]
  var visibleBlocks: [NotebookBlock] = []
  var blockDepth: [String: Int] = [:]
  var branchIDs = Set<String>()
  var descendantCounts: [String: Int] = [:]
  var selectedBlockIDs = Set<String>()
  var onOpenThread: ((String, String) -> Void)?
  var onInlineTaskAction: ((String, NotebookTask) -> Void)?
  var measuredWidth: CGFloat = 0
  var advanceAfterSave = false
  var pendingStep: NotebookOutlineStep?
  var held: [NotebookHeldInput] = []
  var caretMemory: NotebookCaretColumn?
  var saving = NotebookSaving()
  /// The open block shows its source and takes the keyboard.
  var writing = false
  var readsAfterSave = false
  var pendingLink: NotebookPendingLink?
  var pendingSwitch: NotebookBlockTarget?
  var pendingSwitchFocus = true
  var pendingMultiSelect: [String]?
  var pendingBulkOps: [NotebookBulkOp] = []
  var pendingBulkFocusBlockID: String?
  var preserveSelectionAfterBulk = false
  var activePopover: NSPopover?
  var activeSheet: NSWindow?
  var activePromptController: NSViewController?
  var powerState = NotebookPowerState()

  let rail = NSView()
  let railDivider = NSView()
  let railTitle = NSTextField(labelWithString: "Pages")
  let contextLine = NSTextField(labelWithString: "")
  let zoomPath = NotebookZoomPath()
  let tools = NSView()
  var matches: [NotebookMatch]?
  /// What the results are of: the words searched for, or the kind of links.
  var resultsTitle = ""
  var titling: NotebookTitling?
  var busy = false
  var updating = false
  var generation = UUID()
  var requestToken: UUID?
  var needsLoad = false
  var readyProjectID: String?
  var navigation: [(String, String?)] = []
  var navigationPosition = -1
  var zoomID: String? { didSet { indexBlocks() } }
  var revealed: Set<String> = [] { didSet { indexBlocks() } }
  var steps = NotebookSteps()
  /// The page beside that had the keyboard last. Nil when it was this one.
  weak var lastBeside: NotebookWorkspace?
  var completionMatches: [NotebookMatch] = []
  /// Opens a menu at a point of the editor. A menu is its own window, so a check of typing takes it here.
  var presentMenu: (NSMenu, NSPoint, NSView) -> Void = { menu, point, view in
    menu.popUp(positioning: nil, at: point, in: view)
  }
  private var lastSelection: NotebookSelection?

  var onChooseProject: (() -> Void)?
  var onCreateProject: (() -> Void)?
  var onSelectionChanged: ((NotebookSelection?) -> Void)?
  var onResearchAction: ((String, NotebookSelection?) -> Void)?
  /// Set where an agent session has its message box beside the notebook.
  var onAddToChat: ((NotebookQuote) -> Void)? {
    didSet { family.forEach { $0.nameAsk() } }
  }
  /// Direct callback for referencing a selected text span as a chip in the chat composer.
  var onQuoteTextRegion: ((NotebookTextRegion) -> Void)?
  /// Text regions currently attached to the chat composer; kept highlighted persistently.
  var referencedTextRegions: [NotebookTextRegion] = []
  var pendingRevealTextRegion: NotebookTextRegion?
  var hasAppliedEditorRegionHighlights = false
  /// The pasteboard type of words from the conversation, where there is one beside the notebook.
  var answerType: NSPasteboard.PasteboardType?

  var onProjectReady: ((String, String) -> Void)?

  var ownSelection: NotebookSelection? {
    guard let project, let projectID = state.projectID, let revision = state.revision else {
      return nil
    }
    let range = editor.selectedRange()
    let text = editor.string
    let selected = Range(range, in: text).map { String(text[$0]) } ?? ""
    return NotebookSelection(
      project: project,
      projectID: projectID,
      revision: revision,
      pageID: state.pageID,
      blockID: state.blockID,
      text: text,
      selectedText: selected,
      start: Range(range, in: text).map { text[..<$0.lowerBound].unicodeScalars.count })
  }

  func setInspector(_ view: NSView?) {
    inspector?.removeFromSuperview()
    inspector = view
    if let view { inspectorHost.addSubview(view) }
    needsLayout = true
  }

  func setInspectorVisible(_ visible: Bool) {
    inspectorVisible = visible
    state.inspectorVisible = visible
    inspectorHost.isHidden = !visible
    if visible { treeOverlayRequested = false } else { onInspectorHidden?() }
    inspectorButton.state = visible ? .on : .off
    needsLayout = true
    syncLayoutCollapsePreferences()
    remember()
  }

  func bindTree(_ recent: [NotebookRecentProject], bound: Bool = true) {
    treeEnabled = true
    projectTree.bind(recent, folds: state.foldedGroups ?? [], bound: bound)
    projectTree.mode = mode
    treeOverlayRequested = false
    needsLayout = true
  }

  func navigate(pageID: String, blockID: String? = nil) {
    guard !editor.hasMarkedText() else { return }
    if let host, pageID != state.pageID { host.navigate(pageID: pageID, blockID: blockID); return }
    guard !busy else {
      // The page just named is being stored; the one chosen meanwhile opens after it.
      if titling != nil { pendingNavigation = (pageID, blockID) }
      return
    }
    guard settled({ [weak self] in self?.navigate(pageID: pageID, blockID: blockID) }) else { return }
    if state.dirty, pageID == state.pageID, let blockID, blockID != state.blockID {
      openBeside(pageID: pageID, blockID: blockID)
      return
    }
    setMode(mode == .agents ? .notebook : mode)
    if busy {
      // An initial request may already be loading. A selected page is navigated after that load.
      pendingNavigation = (pageID, blockID)
      return
    }
    request("page", pageID: pageID, navigateTo: blockID)
  }

  func reloadIfClean() {
    guard !state.dirty, !busy, titling == nil, project != nil, mode != .agents else { return }
    request(state.pageID == nil ? "today" : "page", pageID: state.pageID, navigateTo: state.blockID)
  }

  var pendingNavigation: (String, String?)?
  var pendingToday = false
  /// An answer of the store is being taken in. It gives the keyboard to nobody who has it elsewhere.
  var answering = false
  /// What this Mac kept for the project could not be read and lies aside.
  var unread = false
  var pendingQuickCapture = false
  var pendingQuestionDetails = false
  var slashAnchor: NSRange?
  let images = NotebookPageImages()

  var onRequest: ((NotebookRequest, @escaping @MainActor @Sendable (Result<NotebookResponse, Error>) -> Void) -> Void)? {
    didSet { loadIfNeeded() }
  }

  init(agents: NSView, defaults: NotebookPreferences = UserDefaults.standard) {
    self.agents = agents
    self.defaults = defaults
    super.init(frame: .zero)
    chrome.attach(self)
    modes.selectedSegment = 0
    modes.selectedSegmentBezelColor = NSColor(srgbRed: 0.04, green: 0.39, blue: 0.33, alpha: 1)
    modes.target = self
    modes.action = #selector(modeControlChanged)
    modes.setAccessibilityLabel("Workspace mode")
    split.isVertical = true
    split.dividerStyle = .thin
    split.delegate = self
    split.addArrangedSubview(agents)
    split.addArrangedSubview(notebook)
    addSubview(modes)
    addSubview(split)
    addSubview(inspectorHost)
    addSubview(inspectorResizeHandle)
    inspectorResizeHandle.isHidden = true
    inspectorResizeHandle.onDrag = { [weak self] x in
      guard let self, self.bounds.width > 0 else { return }
      self.setInspectorWidth(self.bounds.width - x)
    }
    inspectorResizeHandle.onDoubleClick = { [weak self] in self?.resetInspectorWidth() }
    addSubview(projectTree)
    projectTree.isHidden = true
    addSubview(sidebarResizeHandle)
    sidebarResizeHandle.isHidden = true
    sidebarResizeHandle.onDrag = { [weak self] x in
      self?.setSidebarWidth(x)
    }
    sidebarResizeHandle.onDoubleClick = { [weak self] in self?.resetSidebarWidth() }
    addSubview(chrome)
    chrome.isHidden = true
    deskStatus.isHidden = true
    deskStatus.font = .systemFont(ofSize: 11)
    deskStatus.lineBreakMode = .byTruncatingTail
    deskStatus.textColor = Self.quiet
    deskStatus.setAccessibilityIdentifier("workspace.status")
    addSubview(deskStatus)
    prepareNavigationButtons()
    projectTree.onFolds = { [weak self] keys in self?.state.foldedGroups = keys; self?.remember() }
    projectTree.onEscape = { [weak self] in
      self?.treeOverlayRequested = false
      self?.needsLayout = true
    }
    projectTree.onCommand = { [weak self] action, id in
      self?.treeOverlayRequested = false
      self?.needsLayout = true
      self?.onTreeAction?(action, id)
    }
    projectTree.onProject = { [weak self] project in self?.onOpenRecent?(project) }
    addSubview(inspectorButton)
    addSubview(inboxButton)
    addSubview(captureButton)
    notebook.addSubview(notebookContent)
    notebook.addSubview(besideView)
    besideView.isHidden = true
    inspectorHost.isHidden = true
    inspectorButton.setButtonType(.onOff)
    projectTitle.font = .systemFont(ofSize: 12, weight: .medium)
    projectTitle.textColor = NotebookWorkspace.quiet
    projectTitle.lineBreakMode = .byTruncatingTail
    pagesButton.target = self
    pagesButton.action = #selector(selectPage)
    pagesButton.setAccessibilityLabel("Notebook pages")
    backButton.setAccessibilityLabel("Previous notebook page")
    forwardButton.setAccessibilityLabel("Next notebook page")
    [
      openButton, createButton, inspectorButton, inboxButton, captureButton, newPageButton,
      backButton, forwardButton, moreButton, askButton,
    ].forEach { $0.bezelStyle = .rounded }
    // Two quiet words beside the views. A ground shows under the pointer and while the inspector is open.
    for (button, symbol) in [(captureButton, "tray.and.arrow.down"), (inspectorButton, "info.circle")] {
      button.bezelStyle = .accessoryBar
      button.showsBorderOnlyWhileMouseInside = true
      button.font = .systemFont(ofSize: 13)
      button.contentTintColor = Self.text  // This style dims the label color of the system as if the button were off.
      button.image = NSImage(systemSymbolName: symbol, accessibilityDescription: button.title)
      button.toolTip = button.title
    }
    appendButton.setAccessibilityLabel("New notebook block")
    discardButton.setAccessibilityLabel("Discard notebook draft")
    promoteButton.setAccessibilityLabel("Promote block to question")
    heading.font = .systemFont(ofSize: 14, weight: .semibold)
    heading.lineBreakMode = .byTruncatingTail
    status.textColor = NotebookWorkspace.quiet
    status.font = .systemFont(ofSize: 11)
    status.lineBreakMode = .byTruncatingTail
    search.placeholderString = "Search notes"
    search.setAccessibilityLabel("Search notebook")
    search.target = self
    search.action = #selector(find)
    search.sendsWholeSearchString = true
    let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("block"))
    column.title = "Blocks"
    table.addTableColumn(column)
    table.headerView = nil
    table.dataSource = self
    table.delegate = self
    table.rowHeight = 44
    table.action = #selector(tablePressed)
    table.doubleAction = #selector(openBlock)
    table.target = self
    table.usesAlternatingRowBackgroundColors = false
    table.selectionHighlightStyle = .none
    table.allowsMultipleSelection = true
    registerDrops()
    table.setDraggingSourceOperationMask([.move, .copy], forLocal: true)
    table.onMenu = { [weak self] row in self?.lineMenu(row: row) }
    editor.onMenu = { [weak self] menu in self?.editorContextMenu(over: menu) ?? menu }
    table.onKeyDown = { [weak self] event in self?.handleOutlineTableKey(event) ?? false }
    table.style = .plain
    table.backgroundColor = .clear
    table.intercellSpacing = .zero
    table.columnAutoresizingStyle = .lastColumnOnlyAutoresizingStyle
    tableScroll.drawsBackground = false
    table.setAccessibilityLabel("Notebook blocks")
    tableScroll.documentView = table
    tableScroll.hasVerticalScroller = true
    tableScroll.autohidesScrollers = true
    pageTable.addTableColumn(NSTableColumn(identifier: NSUserInterfaceItemIdentifier("page")))
    pageTable.headerView = nil
    pageTable.delegate = self
    pageTable.dataSource = self
    pageTable.rowHeight = 29
    pageTable.style = .inset
    pageTable.backgroundColor = .clear
    pageScroll.drawsBackground = false
    pageTable.setAccessibilityLabel("Project pages")
    pageScroll.documentView = pageTable
    pageScroll.hasVerticalScroller = true
    pageScroll.autohidesScrollers = true
    editor.isRichText = false
    editor.allowsUndo = true
    editor.isAutomaticQuoteSubstitutionEnabled = false
    editor.isAutomaticDashSubstitutionEnabled = false
    editor.isAutomaticTextReplacementEnabled = false
    editor.font = Self.font(false)
    editor.textColor = Self.text
    editor.drawsBackground = false
    editorScroll.drawsBackground = false
    editor.insertionPointColor = Self.ink
    editor.textContainerInset = NSSize(width: 0, height: NotebookLineSpace.above - 1)
    editor.isVerticallyResizable = true
    editor.autoresizingMask = [.width]
    editor.textContainer?.widthTracksTextView = true
    editor.minSize = .zero
    editor.maxSize = NSSize(
      width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
    editor.delegate = self
    editor.onLeave = { [weak self] in self?.editorLostKeyboard() }
    editor.onPaste = { [weak self] pasteboard in self?.handleEditorPaste(pasteboard) ?? false }
    followCopies()
    followInput()
    table.onPress = { [weak self] point in self?.holdPress(point) ?? false }
    images.onLoaded = { [weak self] in self?.redrawRows() }
    editor.setAccessibilityLabel("Notebook block text")
    editorScroll.documentView = editor
    editorScroll.hasVerticalScroller = true
    editorScroll.autohidesScrollers = true
    tabStrip.drawsBackground = false
    tabStrip.documentView = tabRow
    tabStrip.hasHorizontalScroller = true
    tabStrip.autohidesScrollers = true
    tabStrip.setAccessibilityLabel("Open pages")
    tabStrip.isHidden = true
    notebookContent.addSubview(tabStrip)
    tableScroll.contentView.postsBoundsChangedNotifications = true
    NotificationCenter.default.addObserver(
      self,
      selector: #selector(scrollChanged),
      name: NSView.boundsDidChangeNotification,
      object: tableScroll.contentView)
    editorScroll.contentView.postsBoundsChangedNotifications = true
    NotificationCenter.default.addObserver(
      self,
      selector: #selector(scrollChanged),
      name: NSView.boundsDidChangeNotification,
      object: editorScroll.contentView)
    for view in [
      rail, railDivider, railTitle, contextLine, zoomPath, tools, heading, projectTitle, status, search,
      pageScroll, tableScroll, todayButton, appendButton, saveButton, promoteButton, discardButton,
      openButton, createButton, pagesButton, newPageButton, backButton, forwardButton,
      moreButton, askButton, claimsButton,
    ] as [NSView] {
      notebookContent.addSubview(view)
    }
    notebook.isHidden = true
    observeLeaving()
    styleNotebook()
    restoreLayoutPreferences()
    refreshControls()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(agents:defaults:)") }

  @objc private func appendAction() { appendOrCommit() }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    renderedTabs = []
    updateTabs()
    needsLayout = true
  }

  override func layout() {
    super.layout()
    layoutWorkspace()
  }

  func selectProject(_ path: String?) {
    guard path != project else { return }
    endTitle()
    dismissPrompts()
    dismissAutocomplete()
    powerState.selectionAnchorBlockID = nil
    powerState.selectionFocusBlockID = nil
    powerState.pendingModeViewportRestore = false
    putWaitingAside()
    saveDraft()
    remember()
    for stack in stacks { stack.keep([], leaves: true) }
    saving = NotebookSaving(pace: saving.pace)
    generation = UUID()
    requestToken = nil
    busy = false
    project = path
    if let path { defaults.set(path, forKey: "synth.notebook.last-project.v1") }
    else { defaults.removeObject(forKey: "synth.notebook.last-project.v1") }
    besideView.isHidden = true
    response = nil
    draftConflict = nil
    closingTab = nil
    tasks.removeAll()
    selectedBlockIDs.removeAll()
    clearPendingContinuations()
    matches = nil
    readyProjectID = nil
    navigation = []
    navigationPosition = -1
    zoomID = nil
    revealed = []
    steps = NotebookSteps()
    pendingNavigation = nil
    pendingQuickCapture = false
    pendingToday = false
    slashAnchor = nil
    images.forget()
    updating = true
    state = NotebookViewState()
    unread = false
    let hadSavedState = path.map { restoreState(stateKey($0)) } ?? false
    reconcileProjectLayoutPreferences(hadSavedState: hadSavedState)
    state.splitFraction = NotebookSplitGeometry.clampRatio(
      state.splitFraction, fallback: NotebookSplitGeometry.defaultSplitRatio)
    if let ratio = state.inspectorFraction {
      state.inspectorFraction = NotebookSplitGeometry.clampRatio(
        ratio, fallback: NotebookSplitGeometry.defaultInspectorRatio)
    }
    if let ratio = state.documentSplitFraction {
      state.documentSplitFraction = NotebookSplitGeometry.clampRatio(
        ratio, fallback: NotebookSplitGeometry.defaultDocumentRatio)
    }
    needsSplitApply = true
    editor.string = state.draft
    updateTabs()
    search.stringValue = ""
    heading.stringValue = "Notebook"
    projectTitle.stringValue = "Notebook"
    pagesButton.removeAllItems()
    pageTable.reloadData()
    needsLoad = path != nil
    table.reloadData()
    restoreSelection()
    updating = false
    // Going to Split closes the inspector where there is little room. The person had opened it again.
    let inspected = state.inspectorVisible ?? false
    setMode(state.mode)
    setInspectorVisible(inspected)
    refreshControls()
    notifySelection()
  }

  func setMode(_ requested: NotebookMode) {
    let previous = mode
    let switching = previous != requested
    if switching { prepareModeTransition(from: previous, to: requested) }
    if requested == .agents { saveDraft() }
    mode = requested
    state.mode = requested
    projectTree.mode = requested
    if switching {
      if requested == .split && bounds.width > 0 && bounds.width < 1520 && inspectorVisible {
        setInspectorVisible(false)
      }
      onModeChanged?(requested)
    }
    modes.selectedSegment = NotebookMode.allCases.firstIndex(of: requested) ?? 0
    if requested == .agents, let first = window?.firstResponder as? NSView,
      first.isDescendant(of: notebook)
    {
      editorAwaitsKeyboard = first === editor
      window?.makeFirstResponder(nil)
    }
    let wasUpdating = updating
    updating = true
    agents.isHidden = requested == .notebook
    notebook.isHidden = requested == .agents
    if requested != .agents, editorAwaitsKeyboard {
      editorAwaitsKeyboard = false
      let holder = window?.firstResponder as? NSView
      if holder == nil || requested == .notebook && holder?.isDescendant(of: agents) == true { write() }
    }
    needsSplitApply = true
    updating = wasUpdating
    needsLayout = true
    // The line between the halves is a layer of its own, and AppKit moves it only in a layout pass of the split.
    split.needsLayout = true
    remember()
    loadIfNeeded(rereads: previous == .agents && switching && response != nil && matches == nil)
  }

  override func performKeyEquivalent(with event: NSEvent) -> Bool {
    if let answer = besideView.answer(event) ?? daysView.answer(event) { return answer }
    if treeEnabled, event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command],
      event.charactersIgnoringModifiers == "0"
    {
      toggleTree()
      return true
    }
    if mode != .agents,
      event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command, .shift]
    {
      if event.keyCode == 30 { advanceTab(1); return true }
      if event.keyCode == 33 { advanceTab(-1); return true }
    }
    if let focus = window?.firstResponder as? NSView,
      focus.isDescendant(of: inspectorHost) || focus.isDescendant(of: agents) || titling != nil,
      (focus.isDescendant(of: agents) ? ["s", "f", "z", "n"] : ["s", "f", "z"]).contains(event.charactersIgnoringModifiers?.lowercased() ?? "")
    {
      return super.performKeyEquivalent(with: event)
    }
    if mode != .agents, holdCommand(event) { return true }
    if mode != .agents, matches != nil, window?.firstResponder === table,
      event.keyCode == 36 || event.keyCode == 76
    {
      openMatch(table.selectedRow, beside: event.modifierFlags.contains(.shift))
      return true
    }
    if mode != .agents, event.keyCode == 53, powerState.autocompleteController != nil {
      dismissAutocomplete()
      return true
    }
    if mode != .agents, event.keyCode == 53, matches != nil {
      clearResults()
      return true
    }
    if mode != .agents, event.keyCode == 53, window?.firstResponder === editor, state.blockID != nil, !state.dirty,
      !editor.hasMarkedText()
    {
      read()
      return true
    }
    if mode != .agents, event.keyCode == 53, isMultiSelect {
      clearMultiSelection(focusPrimary: true)
      return true
    }
    if mode != .agents, event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.control],
      event.charactersIgnoringModifiers == " "
    {
      completeReference()
      return true
    }
    if mode != .agents,
      event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command]
    {
      switch event.charactersIgnoringModifiers?.lowercased() {
      case "s": if state.dirty { save(); return true }
      case "n": newPage(); return true
      case "f": promptSearch(); return true
      case "z":
        if undoTyping(\.canUndo, UndoManager.undo) { return true }
        restoreRevision(undo: true)
        return true
      default: break
      }
    }
    if event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command, .shift],
      event.charactersIgnoringModifiers?.lowercased() == "d"
    {
      quickCapture()
      return true
    }
    if mode != .agents,
      event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command, .shift],
      event.charactersIgnoringModifiers?.lowercased() == "v"
    {
      if let focus = window?.firstResponder as? NSView,
        focus.isDescendant(of: inspectorHost) || focus.isDescendant(of: agents)
      {
        return super.performKeyEquivalent(with: event)
      }
      return pasteOutlineFromPasteboard(editor.pasteboardProvider(), forceOutline: true)
    }
    if mode != .agents,
      event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command, .shift],
      event.charactersIgnoringModifiers?.lowercased() == "z"
    {
      if undoTyping(\.canRedo, UndoManager.redo) { return true }
      restoreRevision(undo: false)
      return true
    }
    if mode != .agents, onAddToChat != nil,
      event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command],
      event.charactersIgnoringModifiers?.lowercased() == "l"
    {
      pageInHand.addToChat()
      return true
    }
    if event.modifierFlags.intersection(.deviceIndependentFlagsMask) == [.command, .option] {
      switch (event.charactersIgnoringModifiers, event.keyCode) {
      case ("1", _), (_, 18): choose(.agents); return true
      case ("2", _), (_, 19): choose(.notebook); return true
      case ("3", _), (_, 20): choose(.split); return true
      default: break
      }
    }
    return super.performKeyEquivalent(with: event)
  }

  func splitView(_ splitView: NSSplitView, canCollapseSubview subview: NSView) -> Bool {
    false
  }

  func splitView(_ splitView: NSSplitView, shouldHideDividerAt dividerIndex: Int) -> Bool {
    splitView === split && mode != .split
  }

  func splitView(
    _ splitView: NSSplitView,
    constrainMinCoordinate proposedMinimumPosition: CGFloat,
    ofSubviewAt dividerIndex: Int
  ) -> CGFloat {
    guard let bounds = splitCoordinateBounds(for: splitView) else { return proposedMinimumPosition }
    return max(proposedMinimumPosition, bounds.min)
  }

  func splitView(
    _ splitView: NSSplitView,
    constrainMaxCoordinate proposedMaximumPosition: CGFloat,
    ofSubviewAt dividerIndex: Int
  ) -> CGFloat {
    guard let bounds = splitCoordinateBounds(for: splitView) else { return proposedMaximumPosition }
    return min(proposedMaximumPosition, bounds.max)
  }

  func splitView(_ splitView: NSSplitView, resizeSubviewsWithOldSize oldSize: NSSize) {
    guard splitView === split else {
      splitView.adjustSubviews()
      return
    }
    let wasUpdating = updating
    updating = true
    arrangeSplit()
    updating = wasUpdating
  }

  func splitViewDidResizeSubviews(_ notification: Notification) {
    guard mode == .split, !updating, !needsSplitApply, bounds.width > 0, bounds.height > 0 else {
      return
    }
    let extent = split.isVertical ? split.bounds.width : split.bounds.height
    let usable = extent - split.dividerThickness
    let lead = split.isVertical ? agents.frame.width : agents.frame.height
    guard extent > 0, usable > 0 else { return }
    persistSplitRatioFromDrag(Double(lead / usable))
  }

  private func stateKey(_ path: String) -> String { "synth.notebook.workspace.v1." + path }

  func remember() {
    guard let project, !updating else { return }
    state.draft = editor.string
    settleCopies()
    state.selectionLocation = editor.selectedRange().location
    state.selectionLength = editor.selectedRange().length
    state.editorOffset = Double(editorScroll.contentView.bounds.minY)
    if response != nil, matches == nil {
      state.outlineOffset = Double(tableScroll.contentView.bounds.minY)
      if closingTab == nil { snapshotTab() }
    }
    do {
      let encoder = JSONEncoder()
      encoder.outputFormatting = [.sortedKeys]
      let data = try encoder.encode(state)
      defaults.set(data, forKey: stateKey(project))
    } catch {
      status.stringValue = "Notebook view state unavailable"
    }
    notifySelection()
  }

  func notifySelection() {
    let selection = currentSelection
    if selection != lastSelection {
      lastSelection = selection
      onSelectionChanged?(selection)
    }
  }

  @objc private func scrollChanged() { remember(); showEarlierDays() }

  func loadIfNeeded(rereads: Bool = false) {
    guard needsLoad || rereads, mode != .agents, onRequest != nil, !busy else { return }
    needsLoad = false
    reload()
  }

  @objc private func find() {
    if search.stringValue.isEmpty { clearResults(); return }
    request("search", text: search.stringValue)
  }
}
