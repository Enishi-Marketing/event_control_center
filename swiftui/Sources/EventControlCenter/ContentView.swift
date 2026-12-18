import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct ContentView: View {
    @State private var selection: AppSection? = .import
    @EnvironmentObject private var app: AppState

    var body: some View {
        NavigationSplitView {
            List(AppSection.allCases, selection: $selection) { section in
                Label(section.rawValue, systemImage: section.symbol)
                    .tag(section)
            }
            .listStyle(.sidebar)
            .navigationTitle("Control Center")
        } detail: {
            VStack(spacing: 0) {
                Group {
                    switch selection ?? .import {
                    case .import: ImportView()
                    case .search: SearchView()
                    case .utilities: UtilitiesView()
                    case .metadata: MetadataView()
                    case .heroLibrary: HeroLibraryView()
                    case .settings: SettingsView()
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                if let notice = app.notice {
                    Label(notice, systemImage: "checkmark.circle.fill")
                        .font(.subheadline)
                        .padding(.horizontal, 14).padding(.vertical, 10)
                        .background(.regularMaterial, in: Capsule())
                        .padding(.horizontal, 20)
                        .padding(.vertical, 8)
                }
            }
            .frame(minWidth: 780)
        }
        .sheet(isPresented: Binding(
            get: { app.errorMessage != nil },
            set: { if !$0 { app.errorMessage = nil } }
        )) {
            VStack(alignment: .leading, spacing: 12) {
                Label("Event Control Center", systemImage: "exclamationmark.triangle")
                    .font(.headline)
                ScrollView {
                    Text(app.errorMessage ?? "")
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                }
                .frame(maxHeight: 240)
                Divider()
                HStack {
                    Spacer()
                    Button("OK", role: .cancel) { app.errorMessage = nil }
                        .keyboardShortcut(.defaultAction)
                }
            }
            .padding(20)
            .frame(width: 480)
        }
        .onChange(of: app.configuration?.multimediaEventsRoot) { _, root in
            if root?.isEmpty == true { selection = .settings }
        }
    }
}

private struct PageHeader: View {
    let title: String
    let subtitle: String

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 30, weight: .bold, design: .rounded))
            Text(subtitle).foregroundStyle(.secondary)
        }
    }
}

private struct Card<Content: View>: View {
    @ViewBuilder var content: Content

    var body: some View {
        content
            .padding(20)
            .background(Color(nsColor: .windowBackgroundColor).opacity(0.72), in: RoundedRectangle(cornerRadius: 18, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .stroke(.white.opacity(0.08))
                    .allowsHitTesting(false)
            )
    }
}

struct ImportView: View {
    private enum FolderPurpose {
        case source, existingEvent
    }

    @EnvironmentObject private var app: AppState
    @State private var eventName = ""
    @State private var eventDate = Date()
    @State private var destination: ImportDestination = .googleDrive
    @State private var schoolYear = ""
    @State private var description = ""
    @State private var keywords: [String] = []
    @State private var keywordDraft = ""
    @State private var keywordSuggestions: [KeywordSuggestion] = []
    @State private var selectedGrades: Set<String> = []
    @State private var currentFolder: String?
    @State private var sourcePath = ""
    @State private var sourceIsRemovable = false
    @State private var detectedSources: [ImportSourceInfo] = []
    @State private var selectedDetectedSourcePath = ""
    @State private var automaticallySelectedFallback = false
    @State private var sessionGap = 20
    @State private var scan: MediaScan?
    @State private var isScanning = false
    @State private var selectedSessions: Set<Int> = []
    @State private var isImporting = false
    @State private var importProgress: ImportStreamEvent?
    @State private var importStartedAt: Date?
    @State private var pendingSourceCleanup: ImportOutcome?
    @State private var lastImportCheck: ImportCheck?
    @State private var lastFilmcraftResult: FilmcraftResult?
    @State private var lastLightcraftPath: String?
    @State private var isCleaningUpSource = false
    @State private var cleanupProgress: SourceCleanupProgress?
    @State private var cleanupStartedAt = Date()
    @State private var cleanupLastUpdate = Date()
    @State private var retryEjectSource: String?
    @State private var cardCleanupDeleted = 0
    @State private var cardSafetyMessage: String?
    @State private var cardIsSafeToRemove = false
    @State private var choosingFolder = false
    @State private var folderPurpose: FolderPurpose = .source
    @State private var replaceExisting = false
    @State private var confirmReprocess = false
    @AppStorage("uneditedJPGBrightness") private var jpgBrightness = 50.0

    private let gradeGroups = [
        ("School-wide", ["All", "Staff", "Parents"]),
        ("School Sections", ["ELC", "PYP", "MYP", "DP"]),
        ("Early Years", ["Foundation", "Preschool", "PreK", "Kindergarten"]),
        ("Year Levels", (1...12).map { "Grade \($0)" }),
    ]

    private var isReprocessingEvent: Bool { destination == .reprocessEvent }

    private var reprocessedFolderName: String {
        "\(DateFormatter.eventDate.string(from: eventDate)) - \(eventName.trimmingCharacters(in: .whitespacesAndNewlines))"
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                PageHeader(title: "Import media", subtitle: "Prepare an event, review camera sessions, and bring in verified files.")
                eventCard
                if isReprocessingEvent { reprocessSourceCard } else { sourceCard }
                if isScanning { MediaScanProgressPanel() }
                if let scan { scanCard(scan) }
                if let check = lastImportCheck {
                    Card {
                        VStack(alignment: .leading, spacing: 8) {
                            Label(check.warnings.isEmpty ? "Import count check passed" :
                                    (isReprocessingEvent ? "Reprocessing needs attention" : "Import needs attention — keep the source"),
                                  systemImage: check.warnings.isEmpty ? "checkmark.shield.fill" : "exclamationmark.triangle.fill")
                                .foregroundStyle(check.warnings.isEmpty ? Color.green : Color.orange)
                            Text("Verified originals: \(check.verifiedOriginalCount) of \(check.selectedCount) selected")
                            Text("This import: \(check.jpgCount) of \(check.rawPhotoCount) JPG copies · \(check.smallerVideoCount) of \(check.rawVideoCount) smaller video copies")
                            if check.unselectedCount > 0 {
                                Text("Left on source by choice: \(check.unselectedCount) unselected files")
                                    .foregroundStyle(.secondary)
                            }
                            ForEach(check.warnings, id: \.self) { warning in
                                Text(warning).font(.callout).foregroundStyle(.orange)
                            }
                            Button("Open full count report") {
                                NSWorkspace.shared.open(URL(fileURLWithPath: check.reportPath))
                            }
                        }
                    }
                }
                if let path = lastLightcraftPath {
                    Card {
                        Button("Show LightCraft catalog in Finder") {
                            NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
                        }
                    }
                }
                if let result = lastFilmcraftResult {
                    Card { FilmcraftResultPanel(result: result) }
                }
                if let folder = currentFolder {
                    Label("Event folder ready: \(folder)", systemImage: "checkmark.circle.fill")
                        .font(.subheadline).foregroundStyle(.green)
                }
            }
            .padding(28)
            .frame(maxWidth: 1120, alignment: .leading)
        }
        .fileImporter(isPresented: $choosingFolder, allowedContentTypes: [.folder]) { result in
            switch result {
            case .success(let url):
                switch folderPurpose {
                case .source:
                    sourcePath = url.path
                    selectedDetectedSourcePath = ""
                    automaticallySelectedFallback = false
                    sourceIsRemovable = false
                    scan = nil
                    clearCardSafetyStatus()
                case .existingEvent:
                    if isReprocessingEvent {
                        Task { await useReprocessEvent(url.path) }
                    } else {
                        Task { await useExistingEvent(url.path) }
                    }
                }
            case .failure(let error):
                if (error as NSError).code != NSUserCancelledError {
                    app.errorMessage = "Could not choose folder: \(error.localizedDescription)"
                }
            }
        }
        .onChange(of: app.configuration?.defaultSchoolYear) { _, _ in
            applyDefaultSchoolYear()
        }
        .task {
            applyDefaultSchoolYear()
            await monitorRemovableMedia()
        }
        .task { await refreshKeywordVocabulary() }
        .onChange(of: app.configuration?.multimediaEventsRoot) { _, _ in
            Task { await refreshKeywordVocabulary() }
        }
        .onChange(of: sourcePath) { _, path in
            guard !isReprocessingEvent else { return }
            if !path.isEmpty && !isCleaningUpSource {
                clearCardSafetyStatus()
                if !isImporting { lastImportCheck = nil; lastFilmcraftResult = nil; lastLightcraftPath = nil }
            }
        }
        .onChange(of: currentFolder) { _, _ in
            lastImportCheck = nil
            lastFilmcraftResult = nil
            lastLightcraftPath = nil
            pendingSourceCleanup = nil
        }
        .onChange(of: destination) { old, new in
            currentFolder = nil
            if old == .existingEvent || old == .reprocessEvent { eventName = "" }
            if old == .reprocessEvent || new == .reprocessEvent {
                sourcePath = ""
                selectedDetectedSourcePath = ""
                sourceIsRemovable = false
                automaticallySelectedFallback = false
                scan = nil
                selectedSessions = []
                lastImportCheck = nil
                lastFilmcraftResult = nil
                lastLightcraftPath = nil
                pendingSourceCleanup = nil
                clearCardSafetyStatus()
            }
            if new == .existingEvent || new == .reprocessEvent { openFolderPicker(.existingEvent) }
        }
        .alert("Reprocess this event folder?", isPresented: $confirmReprocess) {
            Button("Cancel", role: .cancel) {}
            Button("Reprocess event") { Task { await importSelected() } }
        } message: {
            Text("ECC will rename the selected folder to \(reprocessedFolderName), move all discovered photos and videos into Raw, and run the usual import steps. Existing editing projects stay in place. JPG and smaller-video copies will be refreshed. Media paths may change.")
        }
        .alert(
            "Delete verified imported media and eject the card?",
            isPresented: Binding(
                get: { pendingSourceCleanup != nil },
                set: { if !$0 { pendingSourceCleanup = nil } }
            )
        ) {
            Button("Keep media", role: .cancel) { pendingSourceCleanup = nil }
            Button("Delete and eject", role: .destructive) {
                guard let outcome = pendingSourceCleanup else { return }
                pendingSourceCleanup = nil
                Task { await cleanUpImportedMedia(outcome) }
            }
        } message: {
            let imported = pendingSourceCleanup?.importedSources.count ?? 0
            Text(
                "Only the \(imported) verified photos and videos from this import will be deleted. Unselected media and other files will stay on the card."
            )
        }
    }

    private var eventCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 16) {
                HStack {
                    Label("Event details", systemImage: "calendar.badge.plus").font(.headline)
                    Spacer()
                    Picker("Destination", selection: $destination) {
                        ForEach(ImportDestination.allCases) { Text($0.rawValue).tag($0) }
                    }.pickerStyle(.menu).frame(width: 245)
                        .disabled(app.isWorking || isImporting)
                }
                if destination == .existingEvent {
                    if let currentFolder {
                        Label(eventName.isEmpty ? "Existing event selected" : eventName, systemImage: "folder.badge.checkmark")
                            .font(.subheadline.weight(.semibold)).foregroundStyle(.green)
                        Text(currentFolder).font(.caption).textSelection(.enabled)
                        Text("Existing metadata stays in place. New media will be added to this event.")
                            .font(.caption).foregroundStyle(.secondary)
                        Button("Choose another event folder") { openFolderPicker(.existingEvent) }
                            .disabled(app.isWorking || isImporting)
                    } else {
                        Text("Choose the existing event folder to add media while keeping its metadata.")
                            .font(.subheadline).foregroundStyle(.secondary)
                        Button("Choose existing event folder", systemImage: "folder") { openFolderPicker(.existingEvent) }
                            .disabled(app.isWorking || isImporting)
                    }
                } else {
                    HStack(alignment: .top, spacing: 16) {
                        TextField("Event name", text: $eventName).textFieldStyle(.roundedBorder)
                        DatePicker("Date", selection: $eventDate, displayedComponents: .date).labelsHidden().datePickerStyle(.compact)
                    }
                    TextField("School year", text: $schoolYear).textFieldStyle(.roundedBorder)
                    TagEditor(tags: $keywords, draft: $keywordDraft, suggestions: keywordSuggestions)
                    VStack(alignment: .leading, spacing: 6) {
                        Text("Description")
                            .font(.subheadline.weight(.medium))
                        TextEditor(text: $description)
                            .font(.body)
                            .frame(height: 84)
                            .scrollContentBackground(.hidden)
                            .padding(8)
                            .background(.black.opacity(0.22), in: RoundedRectangle(cornerRadius: 10))
                            .overlay(alignment: .topLeading) {
                                if description.isEmpty {
                                    Text("Add an optional description")
                                        .foregroundStyle(.tertiary)
                                        .padding(.horizontal, 13)
                                        .padding(.vertical, 14)
                                        .allowsHitTesting(false)
                                }
                            }
                            .accessibilityLabel("Description")
                    }
                    Divider()
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 135), spacing: 8)], spacing: 8) {
                        ForEach(Array(gradeGroups.enumerated()), id: \.offset) { _, group in
                            Menu {
                                ForEach(group.1, id: \.self) { grade in
                                    Toggle(grade, isOn: Binding(
                                        get: { selectedGrades.contains(grade) },
                                        set: { isSelected in
                                            if isSelected {
                                                selectedGrades.insert(grade)
                                            } else {
                                                selectedGrades.remove(grade)
                                            }
                                        }
                                    ))
                                }
                            } label: {
                                Label(group.0, systemImage: "checklist")
                            }
                            .menuStyle(.borderedButton)
                        }
                    }
                    if !isReprocessingEvent {
                        HStack {
                            Toggle("Replace metadata if this event already exists", isOn: $replaceExisting).font(.caption).foregroundStyle(.secondary)
                            Spacer()
                            Button {
                                Task { await createEvent() }
                            } label: { Label("Create event", systemImage: "folder.badge.plus") }
                            .buttonStyle(.borderedProminent).disabled(eventName.trimmingCharacters(in: .whitespaces).isEmpty || app.isWorking)
                        }
                    }
                }
            }
        }
        .disabled(isImporting)
    }

    private var reprocessSourceCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 12) {
                Label("Event folder to reprocess", systemImage: "folder.badge.gearshape").font(.headline)
                HStack {
                    Text(sourcePath.isEmpty ? "Choose a single existing event folder." : sourcePath)
                        .lineLimit(2).textSelection(.enabled)
                    Spacer()
                    Button("Choose event folder") { openFolderPicker(.existingEvent) }
                }
                Text("ECC searches the folder and its subfolders, including Finals, for media. ECC-generated copies and editing-project folders are excluded from the scan.")
                    .font(.caption).foregroundStyle(.secondary)
                if !sourcePath.isEmpty {
                    LabeledContent("New folder name", value: reprocessedFolderName)
                    HStack {
                        Spacer()
                        Button { Task { await scanMedia() } } label: {
                            Label("Scan event folder", systemImage: "viewfinder")
                        }
                        .buttonStyle(.bordered)
                    }
                }
            }
        }
        .disabled(app.isWorking || isScanning || isImporting)
    }

    private var sourceCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 14) {
                Label("Import source", systemImage: "externaldrive.fill").font(.headline)
                if detectedSources.isEmpty {
                    Text("Watching for an SD card or other removable media…")
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    Picker("Detected media", selection: Binding(
                        get: { selectedDetectedSourcePath },
                        set: { path in selectDetectedSource(detectedSources.first { $0.path == path }) }
                    )) {
                        Text("Select detected media").tag("").disabled(true)
                        ForEach(detectedSources) { source in
                            Text(source.priority == .last ? "\(source.name) (Use last)" : source.name).tag(source.path)
                        }
                    }
                    .disabled(isImporting || isCleaningUpSource)
                }
                HStack {
                    Text(sourcePath.isEmpty ? "Choose an SD card or media folder." : sourcePath).lineLimit(1).foregroundStyle(sourcePath.isEmpty ? .secondary : .primary)
                    Spacer()
                    Button("Choose media folder") { openFolderPicker(.source) }
                        .disabled(isImporting || isCleaningUpSource)
                }
                if !sourcePath.isEmpty {
                    Text(sourceIsRemovable
                        ? "Removable card: cleanup is offered only after every source file is accounted for and conversions pass."
                        : "Media folder: original files will stay in place after import.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                HStack {
                    Stepper("Session gap: \(sessionGap) minutes", value: $sessionGap, in: 1...120).frame(maxWidth: 260)
                    Spacer()
                    Button { Task { await scanMedia() } } label: { Label("Scan media", systemImage: "viewfinder") }
                        .buttonStyle(.bordered).disabled(sourcePath.isEmpty || app.isWorking || isScanning || isCleaningUpSource)
                }
                if isCleaningUpSource {
                    CardCleanupProgressPanel(
                        progress: cleanupProgress,
                        startedAt: cleanupStartedAt,
                        lastUpdate: cleanupLastUpdate
                    )
                } else if let cardSafetyMessage {
                    CardSafetyPanel(
                        title: cardIsSafeToRemove ? "Safe to pull card" : "Card is not safe to pull",
                        message: cardSafetyMessage,
                        isSafe: cardIsSafeToRemove,
                        isWorking: false
                    )
                    if retryEjectSource != nil {
                        Button("Retry eject", systemImage: "eject") {
                            Task { await retryCardEjection() }
                        }
                        .disabled(app.isWorking)
                    }
                }
            }
        }
    }

    private func scanCard(_ scan: MediaScan) -> some View {
        Card {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    Label(isReprocessingEvent ? "Event media" : "Media sessions", systemImage: "rectangle.stack.badge.play").font(.headline)
                    Spacer()
                    Text("\(scan.photoCount) photos · \(scan.videoCount) videos").foregroundStyle(.secondary)
                }
                if scan.photoCount > 0 {
                    JpgBrightnessControl(level: $jpgBrightness)
                        .disabled(isImporting)
                    Text(isReprocessingEvent ? "Unedited JPGs will be regenerated with this brightness." :
                         "Previews show the selected lift. New unedited JPGs use it when imported.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if let otherFiles = scan.otherFiles, !otherFiles.isEmpty {
                    Text(isReprocessingEvent ? "\(otherFiles.count) other files will remain in the event." :
                         "\(otherFiles.count) other files will stay on the source.")
                        .font(.callout).foregroundStyle(.secondary)
                }
                if !scan.failures.isEmpty {
                    Text(isReprocessingEvent ? "\(scan.failures.count) source read issue(s). Resolve these before reprocessing." :
                         "\(scan.failures.count) source read issue(s). Keep the source; the scan may be incomplete.")
                        .font(.callout).foregroundStyle(.orange)
                }
                ForEach(scan.sessions) { session in
                    SessionRow(session: session, selectedSessions: $selectedSessions, brightness: jpgBrightness)
                        .disabled(isReprocessingEvent || isImporting)
                }
                if isImporting {
                    ImportProgressPanel(
                        progress: importProgress,
                        startedAt: importStartedAt ?? Date()
                    )
                }
                HStack {
                    if !isReprocessingEvent {
                        Button("Select all") { selectedSessions = Set(scan.sessions.map(\.index)) }.buttonStyle(.link)
                        Button("Select none") { selectedSessions = [] }.buttonStyle(.link)
                    } else {
                        Text("All discovered media will be processed.").font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    if isReprocessingEvent {
                        Button { confirmReprocess = true } label: {
                            Label("Reprocess event", systemImage: "folder.badge.gearshape")
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(sourcePath.isEmpty || scan.sessions.isEmpty || !scan.failures.isEmpty ||
                                  eventName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
                                  app.isWorking || isImporting)
                    } else {
                        Button { Task { await importSelected() } } label: { Label("Import selected media", systemImage: "square.and.arrow.down.fill") }
                            .buttonStyle(.borderedProminent).disabled(currentFolder == nil || selectedSessions.isEmpty || app.isWorking || isImporting)
                    }
                }
                if currentFolder == nil && !isReprocessingEvent {
                    Text(destination == .existingEvent ? "Choose the existing event folder to enable importing." : "Create the event first to enable importing.")
                        .font(.caption).foregroundStyle(.orange)
                }
            }
        }
    }

    private func createEvent() async {
        guard destination != .existingEvent, !isReprocessingEvent else { return }
        let date = DateFormatter.eventDate.string(from: eventDate)
        let finalKeywords = KeywordTags.canonicalized(keywords + [keywordDraft], using: keywordSuggestions)
        let payload = CreateEventPayload(eventName: eventName, eventDate: date, destination: destination.rawValue, schoolYear: schoolYear, description: description, keywords: finalKeywords, grades: selectedGrades.sorted(), allowOverwrite: replaceExisting)
        if let result = await app.createEvent(payload) {
            keywords = finalKeywords
            keywordDraft = ""
            currentFolder = result.eventFolder
            app.notice = result.alreadyExisted ? "Event metadata was updated." : "Event created and ready for media."
            Task { await refreshKeywordVocabulary() }
        }
    }

    private func refreshKeywordVocabulary() async {
        keywordSuggestions = await app.keywordVocabulary()
    }

    private func openFolderPicker(_ purpose: FolderPurpose) {
        folderPurpose = purpose
        choosingFolder = true
    }

    private func useExistingEvent(_ folder: String) async {
        guard let event = await app.inspectExistingEvent(folder: folder) else { return }
        guard destination == .existingEvent else { return }
        currentFolder = event.eventFolder
        eventName = event.eventName
        if let date = DateFormatter.eventDate.date(from: event.eventDate) {
            eventDate = date
        }
        app.notice = "Existing event selected. Its metadata will be kept."
    }

    private func useReprocessEvent(_ folder: String) async {
        guard let event = await app.inspectExistingEvent(folder: folder, reprocess: true),
              isReprocessingEvent else { return }
        sourcePath = event.eventFolder
        eventName = event.eventName
        eventDate = DateFormatter.eventDate.date(from: event.eventDate) ?? Date()
        schoolYear = event.schoolYear ?? ""
        applyDefaultSchoolYear()
        description = event.description ?? ""
        keywords = event.keywords ?? []
        keywordDraft = ""
        selectedGrades = Set(event.grades ?? [])
        scan = nil
        lastImportCheck = nil
        lastFilmcraftResult = nil
        lastLightcraftPath = nil
        await scanMedia()
    }

    private func scanMedia() async {
        guard !isScanning, !sourcePath.isEmpty else { return }
        let path = sourcePath
        automaticallySelectedFallback = false
        isScanning = true
        defer { isScanning = false }
        let reprocess = isReprocessingEvent
        if let value = await app.scan(source: path, gap: sessionGap, reprocess: reprocess),
           sourcePath == path, isReprocessingEvent == reprocess, !Task.isCancelled {
            scan = value; selectedSessions = Set(value.sessions.map(\.index))
        }
    }

    private func applyDefaultSchoolYear() {
        guard schoolYear.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              let defaultYear = app.configuration?.defaultSchoolYear.trimmingCharacters(in: .whitespacesAndNewlines),
              !defaultYear.isEmpty else {
            return
        }
        schoolYear = defaultYear
    }

    private func monitorRemovableMedia() async {
        while !Task.isCancelled {
            await refreshDetectedSources()
            try? await Task.sleep(nanoseconds: 2_000_000_000)
        }
    }

    private func refreshDetectedSources() async {
        guard !isReprocessingEvent, !app.isWorking, !isImporting, !isScanning,
              !isCleaningUpSource, pendingSourceCleanup == nil else { return }
        guard let sources = await app.availableSources(), !Task.isCancelled,
              !isReprocessingEvent,
              !app.isWorking, !isImporting, !isScanning, !isCleaningUpSource, pendingSourceCleanup == nil else { return }

        let previousSources = detectedSources
        detectedSources = sources
        let selectedDriveDisappeared = !selectedDetectedSourcePath.isEmpty
            && !sources.contains { $0.path == selectedDetectedSourcePath }
        let normalDriveAvailable = sources.first?.priority == .normal
        guard sourcePath.isEmpty || selectedDriveDisappeared || (automaticallySelectedFallback && normalDriveAvailable) else { return }

        guard let firstSource = sources.first, normalDriveAvailable || cardSafetyMessage == nil else {
            if selectedDriveDisappeared { selectDetectedSource(nil) }
            return
        }
        selectDetectedSource(firstSource, automatically: true)
        if normalDriveAvailable, !previousSources.contains(where: { $0.path == firstSource.path && $0.priority == .normal }) {
            app.notice = "Detected \(firstSource.name). Ready to scan media."
            await scanMedia()
        }
    }

    private func selectDetectedSource(_ source: ImportSourceInfo?, automatically: Bool = false) {
        selectedDetectedSourcePath = source?.path ?? ""
        sourcePath = selectedDetectedSourcePath
        sourceIsRemovable = source?.isRemovable ?? false
        automaticallySelectedFallback = automatically && source?.priority == .last
        scan = nil
        if source != nil { clearCardSafetyStatus() }
    }

    private func importSelected() async {
        let reprocess = isReprocessingEvent
        guard let folder = reprocess ? sourcePath : currentFolder, let scan else { return }
        let importedFromRemovableCard = sourceIsRemovable && !reprocess
        let selectedFilePaths = scan.sessions.filter { reprocess || selectedSessions.contains($0.index) }.flatMap(\.filePaths)
        let finalKeywords = KeywordTags.canonicalized(keywords + [keywordDraft], using: keywordSuggestions)
        let details = reprocess ? CreateEventPayload(
            eventName: eventName, eventDate: DateFormatter.eventDate.string(from: eventDate),
            destination: destination.rawValue, schoolYear: schoolYear, description: description,
            keywords: finalKeywords, grades: selectedGrades.sorted(), allowOverwrite: false
        ) : nil
        let payload = ImportMediaPayload(source: sourcePath, eventFolder: folder, sessionGapMinutes: sessionGap,
                                         sessionIndexes: selectedSessions.sorted(), eventName: eventName,
                                         brightness: Int(jpgBrightness), selectedFilePaths: selectedFilePaths,
                                         reprocessDetails: details)
        isImporting = true
        lastImportCheck = nil
        lastFilmcraftResult = nil
        lastLightcraftPath = nil
        pendingSourceCleanup = nil
        importStartedAt = Date()
        importProgress = ImportStreamEvent(
            type: "progress",
            current: 0,
            total: selectedSessions.count,
            currentFile: nil,
            message: "Preparing import…",
            currentBytes: 0,
            totalBytes: 0,
            bytesPerSecond: 0,
            phase: "Preparing",
            overallCompleted: 0,
            overallTotal: Double(selectedSessions.count),
            outcome: nil,
            error: nil
        )
        defer {
            isImporting = false
            if reprocess {
                self.scan = nil
                selectedSessions = []
            }
        }
        if let outcome = await app.importMedia(payload, onProgress: { event in
            importProgress = event
            if reprocess, let folder = event.eventFolder { sourcePath = folder }
        }) {
            if reprocess {
                sourcePath = outcome.eventFolder ?? outcome.source
                keywords = finalKeywords
                keywordDraft = ""
            }
            app.notice = "\(reprocess ? "Reprocessed" : "Imported") \(outcome.photosImported) photos and \(outcome.videosImported) videos. Generated \(outcome.jpgsGenerated) JPGs and \(outcome.socialVideosGenerated) smaller video copies."
            lastImportCheck = outcome.check
            lastFilmcraftResult = outcome.videosImported > 0 ? outcome.filmcraft : nil
            lastLightcraftPath = outcome.lightcraftPath
            let warnings = (outcome.check?.warnings ?? []) + outcome.failures
            if !warnings.isEmpty {
                app.errorMessage = (reprocess ? "Reprocessing finished with issues. Review the event and its count report.\n\n" :
                                    "Import finished with issues. Keep the source.\n\n") + warnings.prefix(8).joined(separator: "\n")
            }
            app.notifyImportFinished(eventName: eventName, outcome: outcome)
            if importedFromRemovableCard && outcome.check?.cleanupAllowed == true && !outcome.importedSources.isEmpty {
                pendingSourceCleanup = outcome
            }
        }
    }

    private func cleanUpImportedMedia(_ outcome: ImportOutcome) async {
        guard let check = outcome.check, check.cleanupAllowed else { return }
        beginCardCleanup(progress: SourceCleanupProgress(phase: "Checking card", message: "Reviewing the import report…"))
        retryEjectSource = nil
        cardCleanupDeleted = 0
        app.notice = "Checking verified originals before deletion — do not pull the card."
        app.notifyCardSafety(
            title: "Checking card before deletion",
            message: "ECC is verifying the card and archived originals before deleting. Large imports can take several minutes."
        )
        defer { isCleaningUpSource = false }
        let cleanup = SourceCleanupPayload(
            source: outcome.source,
            files: outcome.importedSources,
            importReceipt: check.reportPath
        )
        if let result = await app.cleanupImportedMedia(cleanup, onProgress: { progress in
            cleanupProgress = progress
            cleanupLastUpdate = Date()
        }) {
            cardCleanupDeleted = result.deleted
            if result.deleted > 0 {
                scan = nil
                selectedSessions = []
            }
            if result.ejected {
                completeCardEjection()
            } else {
                if result.deleteFailures.isEmpty && result.deleted == outcome.importedSources.count {
                    retryEjectSource = outcome.source
                }
                showCardCleanupFailure(result)
            }
        } else {
            cardIsSafeToRemove = false
            scan = nil
            selectedSessions = []
            cardSafetyMessage = "Cleanup did not finish. Do not pull the card. Check the error and scan the remaining files again."
            app.notifyCardSafety(
                title: "Card is not safe to pull",
                message: cardSafetyMessage ?? "Cleanup did not finish. Do not pull the card."
            )
        }
    }

    private func beginCardCleanup(progress: SourceCleanupProgress) {
        isCleaningUpSource = true
        cardSafetyMessage = nil
        cardIsSafeToRemove = false
        cleanupProgress = progress
        cleanupStartedAt = Date()
        cleanupLastUpdate = cleanupStartedAt
    }

    private func completeCardEjection() {
        cardIsSafeToRemove = true
        cardSafetyMessage = "The card was ejected. It is safe to pull."
        app.notice = "Deleted \(cardCleanupDeleted) verified file(s) and ejected the card."
        app.notifyCardSafety(title: "Safe to pull card", message: cardSafetyMessage ?? "")
        retryEjectSource = nil
        sourcePath = ""
        selectedDetectedSourcePath = ""
        scan = nil
        selectedSessions = []
    }

    private func showCardCleanupFailure(_ result: SourceCleanupResult) {
        let message = result.ejectMessage.isEmpty ? "The source was not ejected." : result.ejectMessage
        cardIsSafeToRemove = false
        cardSafetyMessage = "Deleted \(cardCleanupDeleted) verified file(s). \(message)"
        if !result.deleteFailures.isEmpty {
            app.errorMessage = "Card cleanup stopped.\n\n" + result.deleteFailures.joined(separator: "\n")
            cardSafetyMessage = (cardSafetyMessage ?? "") + "\n" + result.deleteFailures[0]
        }
        app.notice = "Card cleanup needs attention. Do not pull the card."
        app.notifyCardSafety(
            title: "Card is not safe to pull",
            message: "Deleted \(cardCleanupDeleted) verified file(s). \(message)"
        )
    }

    private func retryCardEjection() async {
        guard let source = retryEjectSource else { return }
        beginCardCleanup(progress: SourceCleanupProgress(phase: "Ejecting card", message: "Retrying normal macOS ejection…"))
        defer { isCleaningUpSource = false }
        if let result = await app.ejectSource(source) {
            if result.ejected {
                completeCardEjection()
            } else {
                showCardCleanupFailure(result)
            }
        } else {
            cardSafetyMessage = "Ejection did not finish. Check the error before pulling the card."
        }
    }

    private func clearCardSafetyStatus() {
        guard !isCleaningUpSource else { return }
        cardSafetyMessage = nil
        cardIsSafeToRemove = false
        retryEjectSource = nil
        cardCleanupDeleted = 0
    }
}

private struct CardCleanupProgressPanel: View {
    let progress: SourceCleanupProgress?
    let startedAt: Date
    let lastUpdate: Date

    var body: some View {
        TimelineView(.periodic(from: startedAt, by: 1)) { context in
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    ProgressView().controlSize(.small)
                    Text(progress?.phase ?? "Checking card").fontWeight(.semibold)
                    Spacer()
                    Text(startedAt, style: .timer).monospacedDigit().foregroundStyle(.secondary)
                }
                if let progress, progress.phase == "Verifying originals", progress.totalBytes > 0 {
                    let fraction = min(Double(progress.verifiedBytes) / Double(progress.totalBytes), 1)
                    ProgressView(value: fraction).tint(.orange)
                    HStack {
                        Text("\(progress.current) of \(progress.total) files verified")
                        Spacer()
                        Text("\(byteCount(progress.verifiedBytes)) / \(byteCount(progress.totalBytes))")
                    }
                    .font(.caption).foregroundStyle(.secondary)
                    if let currentFile = progress.currentFile {
                        Text(URL(fileURLWithPath: currentFile).lastPathComponent)
                            .font(.caption).foregroundStyle(.secondary).lineLimit(1)
                    }
                    if context.date.timeIntervalSince(lastUpdate) > 20 {
                        Text("Waiting for the card or archive to return the next block of data.")
                            .font(.caption).foregroundStyle(.orange)
                    }
                } else if let progress, progress.phase == "Deleting verified files", progress.total > 0 {
                    ProgressView(value: Double(progress.current), total: Double(progress.total)).tint(.orange)
                    Text("\(progress.current) of \(progress.total) files deleted")
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    ProgressView().tint(.orange)
                }
                Text(progress?.message ?? "Checking the import report…")
                    .font(.caption).foregroundStyle(.secondary)
                Label("Keep the card connected until ejection succeeds.", systemImage: "exclamationmark.triangle")
                    .font(.caption.weight(.medium)).foregroundStyle(.orange)
            }
        }
        .padding(12)
        .background(.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 12))
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .stroke(.orange.opacity(0.45))
                .allowsHitTesting(false)
        )
    }

    private func byteCount(_ bytes: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
    }
}

private struct CardSafetyPanel: View {
    let title: String
    let message: String
    let isSafe: Bool
    let isWorking: Bool

    private var tint: Color { isWorking ? .orange : (isSafe ? .green : .red) }

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            if isWorking {
                ProgressView().controlSize(.small).tint(tint)
            } else {
                Image(systemName: isSafe ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                    .foregroundStyle(tint)
            }
            VStack(alignment: .leading, spacing: 4) {
                Text(title).fontWeight(.semibold)
                Text(message).font(.caption).foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
        .padding(12)
        .background(tint.opacity(0.12), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(tint.opacity(0.45))
                .allowsHitTesting(false)
        )
    }
}

private struct MediaScanProgressPanel: View {
    var body: some View {
        HStack(spacing: 12) {
            ProgressView().controlSize(.small)
            VStack(alignment: .leading, spacing: 6) {
                Text("Scanning media").fontWeight(.semibold)
                ProgressView().tint(.cyan)
                Text("Reading the card and grouping files into capture sessions…")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .background(.cyan.opacity(0.08), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(.cyan.opacity(0.3))
                .allowsHitTesting(false)
        )
    }
}

private struct ImportProgressPanel: View {
    let progress: ImportStreamEvent?
    let startedAt: Date

    private var current: Int { progress?.current ?? 0 }
    private var total: Int { max(progress?.total ?? 0, 1) }
    private var overallValue: Double {
        if let completed = progress?.overallCompleted,
           let total = progress?.overallTotal,
           total > 0 {
            return min(max(completed / total, 0), 1)
        }
        let completedFiles = Double(max(current - 1, 0))
        let currentFilePortion = currentFileValue
            ?? (progress?.phase == "Generating previews" ? 1 : 0)
        return min(max((completedFiles + currentFilePortion) / Double(total), 0), 1)
    }
    private var currentFileValue: Double? {
        guard let copied = progress?.currentBytes,
              let size = progress?.totalBytes,
              size > 0 else { return nil }
        return min(max(Double(copied) / Double(size), 0), 1)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if progress?.phase == "Creating smaller video" {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Creating smaller videos").fontWeight(.semibold)
                }
                Text("Original media transfer finished. Compressing from the archived videos.")
                    .font(.caption).foregroundStyle(.secondary)
                SmallerVideoProgressView(
                    current: progress?.current ?? 0, total: progress?.total ?? 0,
                    currentFile: progress?.currentFile, encodedSeconds: progress?.encodedSeconds,
                    durationSeconds: progress?.durationSeconds, message: progress?.message
                )
            } else {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text(progress?.phase?.isEmpty == false ? progress?.phase ?? "Importing" : "Importing media")
                        .fontWeight(.semibold)
                    Spacer()
                    Text(remainingTimeText).monospacedDigit().foregroundStyle(.secondary)
                }
                ProgressView(value: overallValue)
                    .tint(.cyan)
                HStack {
                    Text("\(min(current, total)) of \(total) files")
                    Spacer()
                    if let speed = progress?.bytesPerSecond, speed > 0 {
                        Text("\(ByteCountFormatter.string(fromByteCount: Int64(speed), countStyle: .file))/s")
                    }
                }
                .font(.caption).foregroundStyle(.secondary)
                if let currentFileValue {
                    ProgressView(value: currentFileValue).tint(.blue)
                    HStack {
                        Text(progress?.currentFile.map { URL(fileURLWithPath: $0).lastPathComponent } ?? "Copying file")
                            .lineLimit(1)
                        Spacer()
                        Text(fileProgressText).monospacedDigit()
                    }
                    .font(.caption).foregroundStyle(.secondary)
                } else if let message = progress?.message, !message.isEmpty {
                    Text(message).font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .padding(14)
        .background(.cyan.opacity(0.08), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(.cyan.opacity(0.3))
                .allowsHitTesting(false)
        )
    }

    private var fileProgressText: String {
        guard let copied = progress?.currentBytes, let size = progress?.totalBytes else { return "" }
        return "\(ByteCountFormatter.string(fromByteCount: Int64(copied), countStyle: .file)) / \(ByteCountFormatter.string(fromByteCount: Int64(size), countStyle: .file))"
    }

    private var remainingTimeText: String {
        let fractionalFile = currentFileValue ?? 0
        let completed = Double(max(current - 1, 0)) + fractionalFile
        guard completed > 0.02 else { return "Estimating…" }
        let elapsed = Date().timeIntervalSince(startedAt)
        let remaining = elapsed / completed * (Double(total) - completed)
        guard remaining.isFinite, remaining > 1 else { return "Almost done" }
        return "About \(durationText(remaining)) left"
    }

    private func durationText(_ interval: TimeInterval) -> String {
        let formatter = DateComponentsFormatter()
        formatter.allowedUnits = interval >= 3600 ? [.hour, .minute] : [.minute, .second]
        formatter.unitsStyle = .abbreviated
        formatter.zeroFormattingBehavior = .dropAll
        return formatter.string(from: interval) ?? "a moment"
    }
}

private struct SmallerVideoProgressView: View {
    let current: Int
    let total: Int
    let currentFile: String?
    let encodedSeconds: Double?
    let durationSeconds: Double?
    let message: String?

    private var clip: String? {
        guard let currentFile, !currentFile.isEmpty else { return nil }
        return URL(fileURLWithPath: currentFile).lastPathComponent
    }

    private var completed: Int { min(max(clip == nil ? current : current - 1, 0), total) }

    private var clipFraction: Double? {
        guard clip != nil, let durationSeconds, durationSeconds > 0,
              let encodedSeconds else { return nil }
        return min(max(encodedSeconds / durationSeconds, 0), 1)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if total > 0 {
                ProgressView(value: min(Double(completed) + (clipFraction ?? 0), Double(total)),
                             total: Double(total))
                    .tint(.cyan)
                    .accessibilityLabel("Smaller videos")
                Text("\(completed) of \(total) smaller videos processed")
                    .font(.caption).foregroundStyle(.secondary).monospacedDigit()
            } else {
                ProgressView().tint(.cyan)
            }
            if let clip {
                HStack {
                    Text(clip).lineLimit(1)
                    Spacer()
                    if let clipFraction {
                        Text("\(Int(clipFraction * 100))%").monospacedDigit()
                    }
                }
                .font(.caption).foregroundStyle(.secondary)
                if let clipFraction {
                    ProgressView(value: clipFraction).tint(.blue)
                        .accessibilityLabel("Current video")
                } else {
                    ProgressView().tint(.blue)
                    if let encodedSeconds, encodedSeconds > 0 {
                        Text("Encoded \(formatTime(encodedSeconds)) of video")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
            } else if let message, !message.isEmpty {
                Text(message).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func formatTime(_ seconds: Double) -> String {
        let totalSeconds = Int(max(seconds, 0))
        return String(format: "%d:%02d", totalSeconds / 60, totalSeconds % 60)
    }
}

private struct JPGProgressPanel: View {
    let progress: JPGStreamEvent?
    let regenerating: Bool

    private var total: Int { progress?.total ?? 0 }
    private var completed: Int {
        guard let current = progress?.current else { return 0 }
        return progress?.currentFile?.isEmpty == false ? max(current - 1, 0) : current
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text(regenerating ? "Regenerating JPGs" : "Generating JPGs")
                    .fontWeight(.semibold)
                Spacer()
                if total > 0 {
                    Text("\(completed) of \(total) images")
                        .monospacedDigit().foregroundStyle(.secondary)
                }
            }
            ProgressView(value: Double(completed), total: Double(max(total, 1)))
                .tint(.cyan)
            if let currentFile = progress?.currentFile, !currentFile.isEmpty {
                Text(URL(fileURLWithPath: currentFile).lastPathComponent)
                    .lineLimit(1).font(.caption).foregroundStyle(.secondary)
            } else {
                Text(progress?.message ?? "Preparing JPGs…")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .background(.cyan.opacity(0.08), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(.cyan.opacity(0.3))
                .allowsHitTesting(false)
        )
    }
}

private struct JpgBrightnessControl: View {
    @Binding var level: Double

    var body: some View {
        HStack(spacing: 12) {
            Text("Extra brightness").font(.subheadline.weight(.medium))
            Slider(value: $level, in: 0...100, step: 1)
                .accessibilityLabel("Extra brightness for unedited JPGs")
            Text(level == 0 ? "Auto" : "Auto + \(Int(level))")
                .monospacedDigit()
                .frame(width: 85, alignment: .trailing)
        }
    }
}

private struct SessionRow: View {
    let session: MediaSessionInfo
    @Binding var selectedSessions: Set<Int>
    let brightness: Double

    var body: some View {
        Toggle(isOn: Binding(
            get: { selectedSessions.contains(session.index) },
            set: { isSelected in
                if isSelected {
                    selectedSessions.insert(session.index)
                } else {
                    selectedSessions.remove(session.index)
                }
            }
        )) {
            HStack(spacing: 10) {
                HStack(spacing: 6) {
                    if let thumbnail = session.startThumbnail {
                        ThumbnailPreview(path: thumbnail, brightness: brightness)
                    }
                    if let thumbnail = session.endThumbnail, thumbnail != session.startThumbnail {
                        ThumbnailPreview(path: thumbnail, brightness: brightness)
                    }
                }
                VStack(alignment: .leading, spacing: 3) {
                    Text("Session \(session.index)").fontWeight(.semibold)
                    Text("\(time(session.startTime))–\(time(session.endTime)) · \(session.photoCount) photos · \(session.videoCount) videos")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .toggleStyle(.checkbox)
        .padding(10)
        .background(.black.opacity(0.15), in: RoundedRectangle(cornerRadius: 10))
    }

    private func time(_ value: String) -> String {
        String(value.prefix(16)).replacingOccurrences(of: "T", with: " ")
    }
}

private struct ThumbnailPreview: View {
    let path: String
    let brightness: Double

    var body: some View {
        Group {
            if let image = NSImage(contentsOf: URL(fileURLWithPath: path)) {
                Image(nsImage: image)
                    .resizable()
                    .scaledToFill()
                    .brightness(brightness / 400)
            } else {
                Image(systemName: "photo")
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(.black.opacity(0.25))
            }
        }
        .frame(width: 68, height: 48)
        .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .stroke(.white.opacity(0.9), lineWidth: 1)
                .allowsHitTesting(false)
        )
        .accessibilityLabel("Media preview")
    }
}

struct SearchView: View {
    @EnvironmentObject private var app: AppState
    @State private var index = SearchIndex(records: [], suggestions: [], schoolYears: [], grades: [], keywords: [], errors: [])
    @State private var query = ""
    @State private var source = "All event folders"
    @State private var grade = "All grades"
    @State private var keyword = "All keywords"
    @State private var selected: EventRecord?

    private var filtered: [EventRecord] {
        index.records.filter { record in
            let matchesQuery = query.isEmpty || [record.displayName, record.date, record.description, record.grades.joined(separator: " "), record.keywords.joined(separator: " ")].joined(separator: " ").localizedCaseInsensitiveContains(query)
            return matchesQuery && (grade == "All grades" || record.grades.contains(grade)) && (keyword == "All keywords" || record.keywords.contains { KeywordTags.key($0) == KeywordTags.key(keyword) })
        }.sorted { $0.date > $1.date }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            PageHeader(title: "Find events", subtitle: "Search every indexed metadata file across your event folders.")
            Card {
                HStack(spacing: 12) {
                    TextField("Search name, date, grade, keyword…", text: $query).textFieldStyle(.roundedBorder)
                    Picker("Source", selection: $source) { ForEach(["All event folders", "Current year", "Google Drive", "Local Events"], id: \.self) { Text($0) } }.frame(width: 165)
                    Picker("Grade", selection: $grade) { ForEach(["All grades"] + index.grades, id: \.self) { Text($0) } }.frame(width: 135)
                    Picker("Keyword", selection: $keyword) { ForEach(["All keywords"] + index.keywords, id: \.self) { Text($0) } }.frame(width: 150)
                    Button { Task { await refresh() } } label: { Image(systemName: "arrow.clockwise") }.help("Refresh search index")
                }
            }
            HSplitView {
                List(filtered, selection: $selected) { record in
                    VStack(alignment: .leading, spacing: 5) {
                        HStack { Text(record.displayName).fontWeight(.semibold); Spacer(); Text(record.date).foregroundStyle(.secondary) }
                        Text("\(record.photoCount) photos · \(record.videoCount) videos · \(record.sourceName)").font(.caption).foregroundStyle(.secondary)
                    }.padding(.vertical, 4).tag(record)
                }.frame(minWidth: 430)
                VStack(alignment: .leading, spacing: 14) {
                    if let selected {
                        Text(selected.displayName).font(.title2.bold())
                        LabeledContent("Date", value: selected.date)
                        LabeledContent("School year", value: selected.schoolYear)
                        LabeledContent("Grades", value: selected.grades.joined(separator: ", "))
                        LabeledContent("Keywords", value: selected.keywords.joined(separator: ", "))
                        Text(selected.description.isEmpty ? "No description" : selected.description).foregroundStyle(.secondary)
                        Spacer()
                        Button("Open in Finder", systemImage: "folder") { NSWorkspace.shared.open(URL(fileURLWithPath: selected.eventFolder)) }.buttonStyle(.bordered)
                    } else {
                        ContentUnavailableView("No event selected", systemImage: "magnifyingglass", description: Text("Choose an event to inspect its metadata."))
                    }
                }.padding(20).frame(minWidth: 300, maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }
            Text("Showing \(filtered.count) of \(index.records.count) events").font(.caption).foregroundStyle(.secondary)
        }
        .padding(28).task { await refresh() }
    }

    private func refresh() async {
        if let result = await app.search(source: source) {
            index = result
            selected = nil
            if !result.errors.isEmpty { app.notice = "Loaded events with \(result.errors.count) metadata warning(s)." }
        }
    }
}

struct UtilitiesView: View {
    private enum FolderPurpose {
        case event, year, sheets, archiveSource, archiveDrive, downloadEvent
    }

    @EnvironmentObject private var app: AppState
    @AppStorage("uneditedJPGBrightness") private var jpgBrightness = 50.0
    @State private var eventFolder = ""
    @State private var isGeneratingJPGs = false
    @State private var regeneratingJPGs = false
    @State private var jpgProgress: JPGStreamEvent?
    @State private var isCompressingVideos = false
    @State private var videoProgress: SocialVideoStreamEvent?
    @State private var videoSummary: String?
    @State private var preparingFilmcraft = false
    @State private var filmcraftProgress: FilmcraftStreamEvent?
    @State private var filmcraftResult: FilmcraftResult?
    @State private var choosingFolder = false
    @State private var folderPurpose: FolderPurpose = .event
    @State private var yearRoot = ""
    @State private var sheetsRoot = ""
    @State private var confirmingSheetSync = false
    @State private var archiveSourceRoot = ""
    @State private var archiveDriveRoot = ""
    @State private var archiveCandidates: [ArchiveCandidate] = []
    @State private var selectedArchiveCandidates: Set<String> = []
    @AppStorage("hideAlreadyArchivedEvents") private var hideAlreadyArchivedEvents = true
    @State private var confirmingArchive = false
    @State private var archiveSummary: ArchiveRunResult?
    @State private var archiveStatus = "Choose the local and shared-drive event folders."

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                PageHeader(title: "Utilities", subtitle: "Maintain derivative files and bring event metadata back into sync.")
                Card {
                    VStack(alignment: .leading, spacing: 14) {
                        Label("Unedited JPGs", systemImage: "photo.stack").font(.headline)
                        Text(eventFolder.isEmpty ? "Choose an event folder to generate JPG previews." : eventFolder).lineLimit(1).foregroundStyle(eventFolder.isEmpty ? .secondary : .primary)
                        Text("Dark photos get an automatic lift. Choose extra brightness below; regenerate all to apply it to existing JPGs.")
                            .font(.caption).foregroundStyle(.secondary)
                        JpgBrightnessControl(level: $jpgBrightness)
                            .disabled(app.isWorking || isGeneratingJPGs)
                        HStack {
                            Button("Choose event folder") { openFolderPicker(.event) }
                                .disabled(app.isWorking || isGeneratingJPGs)
                            Spacer()
                            Button("Generate missing JPGs") { Task { await createJPGs(false) } }
                                .buttonStyle(.borderedProminent)
                                .disabled(eventFolder.isEmpty || app.isWorking || isGeneratingJPGs)
                            Button("Regenerate all") { Task { await createJPGs(true) } }
                                .disabled(eventFolder.isEmpty || app.isWorking || isGeneratingJPGs)
                        }
                        if isGeneratingJPGs {
                            JPGProgressPanel(progress: jpgProgress, regenerating: regeneratingJPGs)
                        }
                    }
                }
                staffVideoCard
                Card {
                    VStack(alignment: .leading, spacing: 12) {
                        Label("FilmCraft assemblies", systemImage: "film.stack").font(.headline)
                        Text(eventFolder.isEmpty ? "Choose an ECC event folder." : eventFolder).lineLimit(2)
                        Text("Refresh the media library, link existing smaller videos, and prepare three chronological timelines. Edited projects and timelines are preserved in a refreshed project.")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack {
                            Button("Choose event folder") { openFolderPicker(.event) }.disabled(app.isWorking)
                            Spacer()
                            Button("Prepare / repair FilmCraft") { Task { await prepareFilmcraft() } }
                                .buttonStyle(.borderedProminent).disabled(eventFolder.isEmpty || app.isWorking)
                        }
                        if preparingFilmcraft {
                            ProgressView(filmcraftProgress?.message ?? "Preparing FilmCraft…")
                        }
                        if let result = filmcraftResult { FilmcraftResultPanel(result: result) }
                    }
                }
                Card {
                    VStack(alignment: .leading, spacing: 14) {
                        Label("Metadata counts", systemImage: "number.circle").font(.headline)
                        Text(yearRoot.isEmpty ? (app.configuration?.eventRoot ?? "Choose a year folder.") : yearRoot).lineLimit(1).foregroundStyle(.secondary)
                        HStack { Button("Choose year folder") { openFolderPicker(.year) }; Spacer(); Button("Count photos and videos") { Task { await refreshCounts() } }.buttonStyle(.borderedProminent).disabled((yearRoot.isEmpty && (app.configuration?.eventRoot.isEmpty ?? true)) || app.isWorking) }
                    }
                }
                Card {
                    VStack(alignment: .leading, spacing: 14) {
                        Label("Google Sheets sync", systemImage: "tablecells.badge.ellipsis").font(.headline)
                        Text(sheetsRoot.isEmpty ? (app.configuration?.eventRoot ?? "Choose an event root to sync.") : sheetsRoot)
                            .lineLimit(1).foregroundStyle(.secondary)
                        Text("Syncs every event metadata file in this folder to the configured Google Sheet.")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack {
                            Button("Choose event root") { openFolderPicker(.sheets) }
                            Spacer()
                            Button("Sync all events") { confirmingSheetSync = true }
                                .buttonStyle(.borderedProminent)
                                .disabled((sheetsRoot.isEmpty && (app.configuration?.eventRoot.isEmpty ?? true)) || app.isWorking)
                        }
                    }
                }
                archiveCard
            }.padding(28).frame(maxWidth: 1050, alignment: .leading)
        }
        .fileImporter(isPresented: $choosingFolder, allowedContentTypes: [.folder]) { result in
            switch result {
            case .success(let url):
                switch folderPurpose {
                case .event: eventFolder = url.path
                case .year: yearRoot = url.path
                case .sheets: sheetsRoot = url.path
                case .archiveSource:
                    archiveSourceRoot = url.path
                    Task { await loadArchiveCandidates() }
                case .downloadEvent:
                    Task { await downloadEvent(url.path) }
                case .archiveDrive:
                    archiveDriveRoot = url.path
                    Task { await loadArchiveCandidates() }
                }
            case .failure(let error):
                if (error as NSError).code != NSUserCancelledError {
                    app.errorMessage = "Could not choose folder: \(error.localizedDescription)"
                }
            }
        }
        .alert("Sync all events to Google Sheets?", isPresented: $confirmingSheetSync) {
            Button("Cancel", role: .cancel) {}
            Button("Sync") { Task { await syncGoogleSheets() } }
        } message: {
            Text("This will update the configured Google Sheet with metadata from every event in the selected folder.")
        }
        .alert("Archive selected events?", isPresented: $confirmingArchive) {
            Button("Cancel", role: .cancel) {}
            Button("Archive", role: .destructive) { Task { await archiveSelectedEvents() } }
        } message: {
            Text("This moves \(selectedArchiveCandidates.count) selected local event folder(s) to the shared drive and leaves shortcuts in their original locations. If an event already exists on the shared drive, its local copy is removed and replaced with a shortcut; local changes are not copied to the drive.")
        }
        .task { setArchiveDefaults() }
        .onChange(of: app.configuration?.localEventsRoot) { _, _ in setArchiveDefaults() }
    }

    private var archiveCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 14) {
                Label("Archive local events", systemImage: "archivebox").font(.headline)
                Text("Move completed local events to the shared drive and leave a shortcut in place. Events already on the shared drive are replaced locally with shortcuts.")
                    .font(.caption).foregroundStyle(.secondary)
                archiveLocationRow("Local Events", path: archiveSourceRoot, action: { openFolderPicker(.archiveSource) })
                archiveLocationRow("Shared drive Events", path: archiveDriveRoot, action: { openFolderPicker(.archiveDrive) })
                HStack {
                    Button("Browse event folder to download…", systemImage: "arrow.down.circle") { openFolderPicker(.downloadEvent) }
                        .disabled(archiveSourceRoot.isEmpty || archiveDriveRoot.isEmpty || app.isWorking)
                    Text("Copies a shared-drive event to Local Events, replacing its shortcut.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                HStack {
                    Text("Available events").font(.subheadline.weight(.medium))
                    Spacer()
                    Toggle("Hide already archived", isOn: $hideAlreadyArchivedEvents)
                        .toggleStyle(.switch)
                        .controlSize(.small)
                    Text("\(visibleArchiveCandidates.count) shown")
                        .font(.caption).foregroundStyle(.secondary)
                    Button("Refresh") { Task { await loadArchiveCandidates() } }
                        .disabled(archiveSourceRoot.isEmpty || archiveDriveRoot.isEmpty || app.isWorking)
                }
                if archiveCandidates.isEmpty {
                    ContentUnavailableView(
                        "No dated event folders found",
                        systemImage: "archivebox",
                        description: Text(archiveStatus)
                    )
                        .frame(maxWidth: .infinity).padding(.vertical, 10)
                } else if visibleArchiveCandidates.isEmpty {
                    ContentUnavailableView(
                        "All events already archived",
                        systemImage: "checkmark.circle",
                        description: Text("Turn off Hide already archived to see them.")
                    )
                        .frame(maxWidth: .infinity).padding(.vertical, 10)
                } else {
                    List(visibleArchiveCandidates, selection: $selectedArchiveCandidates) { candidate in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(candidate.name).fontWeight(.medium)
                            Text("\(candidate.year) → \(candidate.destination)").font(.caption).foregroundStyle(.secondary).lineLimit(1)
                            Label(
                                candidate.availabilityLabel,
                                systemImage: candidate.isReadyToArchive ? "checkmark.circle" : "info.circle"
                            )
                            .font(.caption)
                            .foregroundStyle(candidate.isReadyToArchive ? .green : .secondary)
                        }
                        .padding(.vertical, 3)
                        .opacity(candidate.isReadyToArchive ? 1 : 0.65)
                        .tag(candidate.id)
                        .disabled(!candidate.isReadyToArchive)
                    }
                    .frame(height: 190)
                }
                Text(archiveStatus).font(.caption).foregroundStyle(.secondary)
                if let archiveSummary {
                    Text("Last archive: \(archiveSummary.moved) archived · \(archiveSummary.skipped) skipped · \(archiveSummary.failed) failed")
                        .font(.caption).foregroundStyle(archiveSummary.failed == 0 ? Color.secondary : Color.orange)
                }
                HStack {
                    Button("Select all") { selectedArchiveCandidates = Set(archiveCandidates.filter(\.isReadyToArchive).map(\.id)) }.buttonStyle(.link)
                    Button("Select none") { selectedArchiveCandidates = [] }.buttonStyle(.link)
                    Spacer()
                    Button("Archive selected", systemImage: "archivebox.fill") { confirmingArchive = true }
                        .buttonStyle(.borderedProminent)
                        .disabled(selectedArchiveCandidates.isEmpty || app.isWorking)
                }
            }
        }
    }

    private var visibleArchiveCandidates: [ArchiveCandidate] {
        archiveCandidates.filter { !hideAlreadyArchivedEvents || !$0.alreadyArchived }
    }

    private func archiveLocationRow(_ label: String, path: String, action: @escaping () -> Void) -> some View {
        HStack {
            Text(label).foregroundStyle(.secondary).frame(width: 130, alignment: .leading)
            Text(path.isEmpty ? "Choose a folder" : path).lineLimit(1).foregroundStyle(path.isEmpty ? .secondary : .primary)
            Spacer()
            Button("Choose…", action: action)
        }
    }

    private func openFolderPicker(_ purpose: FolderPurpose) {
        folderPurpose = purpose
        choosingFolder = true
    }

    private func setArchiveDefaults() {
        guard let configuration = app.configuration else { return }
        if archiveSourceRoot.isEmpty { archiveSourceRoot = configuration.localEventsRoot }
        if archiveDriveRoot.isEmpty { archiveDriveRoot = configuration.multimediaEventsRoot }
        if archiveCandidates.isEmpty { Task { await loadArchiveCandidates() } }
    }

    private func loadArchiveCandidates() async {
        guard !archiveSourceRoot.isEmpty, !archiveDriveRoot.isEmpty else {
            archiveStatus = "Choose both event folders, then refresh."
            return
        }
        if let candidates = await app.archiveCandidates(sourceRoot: archiveSourceRoot, archiveRoot: archiveDriveRoot) {
            archiveCandidates = candidates
            selectedArchiveCandidates = Set(candidates.filter(\.isReadyToArchive).map(\.id))
            let ready = candidates.filter(\.isReadyToArchive).count
            let archived = candidates.filter(\.alreadyArchived).count
            let existing = candidates.filter { $0.destinationExists && !$0.alreadyArchived }.count
            archiveStatus = candidates.isEmpty
                ? "No folders beginning with a date (YYYY.MM.DD) were found in the selected Local Events folder."
                : "Found \(candidates.count) event folder(s): \(ready) ready, \(archived) already archived, \(existing) already on the shared drive."
        } else {
            archiveStatus = "Could not read the selected Local Events folder. Check the error message, then try Refresh again."
        }
    }

    private func downloadEvent(_ folder: String) async {
        archiveStatus = "Copying event to Local Events…"
        if let destination = await app.downloadEvent(eventFolder: folder, sourceRoot: archiveSourceRoot, archiveRoot: archiveDriveRoot) {
            await loadArchiveCandidates()
            archiveStatus = "Downloaded to \(destination)"
            app.notice = "Event downloaded to Local Events."
        } else {
            archiveStatus = "Download failed. See the error message."
        }
    }

    private func archiveSelectedEvents() async {
        let folders = archiveCandidates
            .filter { $0.isReadyToArchive && selectedArchiveCandidates.contains($0.id) }
            .map(\.source)
        guard let result = await app.archiveEvents(sourceRoot: archiveSourceRoot, archiveRoot: archiveDriveRoot, eventFolders: folders) else { return }
        archiveSummary = result
        app.notice = "Archive complete: \(result.moved) archived, \(result.skipped) skipped, \(result.failed) failed."
        await loadArchiveCandidates()
    }

    private var staffVideoCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 14) {
                Label("Smaller Videos", systemImage: "video.badge.waveform").font(.headline)
                Text(eventFolder.isEmpty ? "Choose an event folder, including one on Google Drive." : eventFolder)
                    .lineLimit(1).foregroundStyle(.secondary)
                Text("Creates smaller MP4 files in Raw/Smaller Videos, alongside Raw/Videos. Keeps 1080p dimensions; only larger clips are resized. About 40 MB per minute or less, with audio. Originals stay in Raw/Videos.")
                    .font(.caption).foregroundStyle(.secondary)
                HStack {
                    Button("Choose event folder") { openFolderPicker(.event) }
                        .disabled(app.isWorking)
                    Spacer()
                    Button("Create missing copies") { Task { await compressVideos(false) } }
                        .disabled(eventFolder.isEmpty || app.isWorking)
                    Button("Rebuild compressed copies") { Task { await compressVideos(true) } }
                        .buttonStyle(.borderedProminent)
                        .disabled(eventFolder.isEmpty || app.isWorking)
                }
                if isCompressingVideos {
                    HStack {
                        ProgressView().controlSize(.small)
                        Text("Creating smaller videos").fontWeight(.semibold)
                        Spacer()
                    }
                    SmallerVideoProgressView(
                        current: videoProgress?.current ?? 0, total: videoProgress?.total ?? 0,
                        currentFile: videoProgress?.currentFile, encodedSeconds: videoProgress?.encodedSeconds,
                        durationSeconds: videoProgress?.durationSeconds,
                        message: videoProgress?.message ?? "Preparing video copies…"
                    )
                }
                if let videoSummary { Text(videoSummary).font(.caption).textSelection(.enabled) }
            }
        }
    }

    private func compressVideos(_ regenerate: Bool) async {
        guard !isCompressingVideos else { return }
        isCompressingVideos = true
        videoProgress = nil
        videoSummary = nil
        defer { isCompressingVideos = false }
        if let result = await app.generateSocialVideos(folder: eventFolder, regenerateAll: regenerate, onProgress: { videoProgress = $0 }) {
            let sourceSize = ByteCountFormatter.string(fromByteCount: result.sourceBytes, countStyle: .file)
            let outputSize = ByteCountFormatter.string(fromByteCount: result.outputBytes, countStyle: .file)
            videoSummary = "\(result.generated) copies created, \(result.skipped) unchanged, \(result.failed) failed. New copies: \(sourceSize) → \(outputSize)."
            app.notice = videoSummary ?? "Video compression complete."
            if !result.failures.isEmpty { app.errorMessage = result.failures.prefix(5).joined(separator: "\n") }
        }
    }

    private func createJPGs(_ regenerate: Bool) async {
        guard !isGeneratingJPGs else { return }
        isGeneratingJPGs = true
        regeneratingJPGs = regenerate
        jpgProgress = nil
        defer { isGeneratingJPGs = false }
        if let result = await app.generateJPGs(
            folder: eventFolder,
            regenerateAll: regenerate,
            brightness: Int(jpgBrightness),
            onProgress: { jpgProgress = $0 }
        ) {
            app.notice = "JPGs: \(result.generated) generated, \(result.skipped) unchanged, \(result.failed) failed."
        }
    }

    private func prepareFilmcraft() async {
        preparingFilmcraft = true
        filmcraftResult = nil
        defer { preparingFilmcraft = false }
        filmcraftResult = await app.prepareFilmcraft(folder: eventFolder) { filmcraftProgress = $0 }
    }

    private func refreshCounts() async {
        let root = yearRoot.isEmpty ? app.configuration?.eventRoot ?? "" : yearRoot
        if let result = await app.updateMediaCounts(root: root) {
            app.notice = "Checked \(result.found) events: \(result.updated) metadata file(s) updated."
        }
    }

    private func syncGoogleSheets() async {
        let root = sheetsRoot.isEmpty ? app.configuration?.eventRoot ?? "" : sheetsRoot
        if let result = await app.syncGoogleSheets(root: root) {
            app.notice = "Google Sheets: \(result.synced) synced, \(result.partial) partial, \(result.failed) failed."
            if !result.failures.isEmpty {
                let details = result.failures.prefix(5).joined(separator: "\n")
                let remainder = result.failures.count > 5
                    ? "\n…and \(result.failures.count - 5) more failure(s)."
                    : ""
                app.errorMessage = "Google Sheets sync could not complete:\n\n\(details)\(remainder)"
            }
        }
    }
}

struct MetadataView: View {
    var body: some View {
        VStack {
            ContentUnavailableView("Metadata workspace", systemImage: "doc.text.magnifyingglass", description: Text("Use Find Events to inspect existing metadata. Direct metadata editing can be added here without changing the Python data model."))
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct SettingsView: View {
    @EnvironmentObject private var app: AppState
    @State private var eventYear = ""
    @State private var sharedRoot = ""
    @State private var localRoot = ""
    @State private var sheetsCredentialsFile = ""
    @State private var sheetsSpreadsheetID = ""
    @State private var sheetsWorksheetName = "Events"
    @State private var choosingSheetsCredentials = false
    @State private var choosingSharedRoot = false
    @State private var choosingLocalRoot = false
    @State private var choosingLightroomTemplate = false
    @State private var choosingPremiereTemplate = false
    @State private var lightroomTemplateDir = ""
    @State private var premiereTemplate = ""
    @State private var importDrives: [ImportDriveSetting]?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                PageHeader(title: "Settings", subtitle: "These folders and defaults are saved locally on this Mac.")
                Card {
                    VStack(alignment: .leading, spacing: 16) {
                        Label("Event locations", systemImage: "externaldrive.connected.to.line.below").font(.headline)
                        Grid(alignment: .leading, verticalSpacing: 14) {
                            GridRow { Text("Default year").foregroundStyle(.secondary); TextField("2026-27", text: $eventYear).textFieldStyle(.roundedBorder) }
                            GridRow { Text("Shared drive").foregroundStyle(.secondary); HStack { TextField("Shared-drive events root", text: $sharedRoot).textFieldStyle(.roundedBorder); Button("Choose folder") { choosingSharedRoot = true } } }
                            GridRow { Text("Local events").foregroundStyle(.secondary); HStack { TextField("Local events root", text: $localRoot).textFieldStyle(.roundedBorder); Button("Choose folder") { choosingLocalRoot = true } } }
                        }
                        Text("Year folders use the short form, such as 2026-27. The corresponding school year is calculated by the Python backend.").font(.caption).foregroundStyle(.secondary)
                        HStack { Spacer(); Button("Save settings") { Task { await save() } }.buttonStyle(.borderedProminent).disabled(eventYear.isEmpty || sharedRoot.isEmpty || localRoot.isEmpty || app.isWorking) }
                    }
                }
                importDrivesCard
                Card {
                    VStack(alignment: .leading, spacing: 16) {
                        Label("Editing project templates", systemImage: "square.on.square").font(.headline)
                        HStack { TextField("Included Lightroom template", text: $lightroomTemplateDir).textFieldStyle(.roundedBorder); Button("Choose folder") { choosingLightroomTemplate = true } }
                        HStack { TextField("Included Premiere template", text: $premiereTemplate).textFieldStyle(.roundedBorder); Button("Choose file") { choosingPremiereTemplate = true } }
                        Text("Blank Lightroom, Premiere, and Filmcraft projects are included. Leave these fields empty to use the included Lightroom and Premiere templates, or choose your own.").font(.caption).foregroundStyle(.secondary)
                    }
                }
                Card {
                    VStack(alignment: .leading, spacing: 16) {
                        Label("Google Sheets", systemImage: "tablecells").font(.headline)
                        Grid(alignment: .leading, verticalSpacing: 14) {
                            GridRow {
                                Text("Service account").foregroundStyle(.secondary)
                                HStack {
                                    TextField("Service-account JSON file", text: $sheetsCredentialsFile)
                                        .textFieldStyle(.roundedBorder)
                                    Button("Choose file") { choosingSheetsCredentials = true }
                                }
                            }
                            GridRow { Text("Spreadsheet ID").foregroundStyle(.secondary); TextField("Google Sheet ID", text: $sheetsSpreadsheetID).textFieldStyle(.roundedBorder) }
                            GridRow { Text("Worksheet").foregroundStyle(.secondary); TextField("Events", text: $sheetsWorksheetName).textFieldStyle(.roundedBorder) }
                        }
                        Text("Share the spreadsheet with the service-account email. These settings stay on this Mac and the JSON file is never copied into the project.")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                if let config = app.configuration {
                    Card { VStack(alignment: .leading, spacing: 8) { Text("Active destinations").font(.headline); LabeledContent("Shared drive", value: config.eventRoot); LabeledContent("Local", value: config.localEventRoot) } }
                }
            }.padding(28).frame(maxWidth: 1000, alignment: .leading)
        }
        .onChange(of: app.configuration?.defaultEventYear) { _, _ in fillFromConfig() }
        .onAppear { fillFromConfig() }
        .task { await refreshImportDrives() }
        .fileImporter(isPresented: $choosingSheetsCredentials, allowedContentTypes: [.json]) { result in
            if case .success(let url) = result { sheetsCredentialsFile = url.path }
        }
        .fileImporter(isPresented: $choosingSharedRoot, allowedContentTypes: [.folder]) { result in
            if case .success(let url) = result { sharedRoot = url.path }
        }
        .fileImporter(isPresented: $choosingLocalRoot, allowedContentTypes: [.folder]) { result in
            if case .success(let url) = result { localRoot = url.path }
        }
        .fileImporter(isPresented: $choosingLightroomTemplate, allowedContentTypes: [.folder]) { result in
            if case .success(let url) = result { lightroomTemplateDir = url.path }
        }
        .fileImporter(isPresented: $choosingPremiereTemplate, allowedContentTypes: [.data]) { result in
            if case .success(let url) = result { premiereTemplate = url.path }
        }
    }

    private var importDrivesCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Label("Import drives", systemImage: "externaldrive").font(.headline)
                    Spacer()
                    Button("Refresh drives") { Task { await refreshImportDrives() } }
                        .disabled(app.isWorking)
                }
                Text("Use last keeps a drive below normal sources and waits for you to scan it. Ignore hides it from detected media. You can still use Choose media folder.")
                    .font(.caption).foregroundStyle(.secondary)
                if let importDrives {
                    if importDrives.isEmpty {
                        Text("No import drives detected. Connect a drive and refresh.")
                            .foregroundStyle(.secondary)
                    }
                    ForEach(importDrives) { drive in
                        HStack {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(drive.name)
                                Text(drive.path ?? "Disconnected")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Picker("Priority for \(drive.name)", selection: Binding(
                                get: { drive.priority },
                                set: { priority in
                                    Task {
                                        if let drives = await app.saveImportDrivePriority(priority, for: drive) {
                                            self.importDrives = drives
                                        }
                                    }
                                }
                            )) {
                                ForEach(ImportDrivePriority.allCases, id: \.self) { priority in
                                    Text(priority.title).tag(priority)
                                }
                            }
                            .labelsHidden()
                            .disabled(app.isWorking)
                        }
                    }
                } else if app.isWorking {
                    ProgressView().controlSize(.small)
                }
            }
        }
    }

    private func refreshImportDrives() async {
        if let drives = await app.importDriveSettings() { importDrives = drives }
    }

    private func fillFromConfig() {
        guard let config = app.configuration else { return }
        if eventYear.isEmpty { eventYear = config.defaultEventYear }
        if sharedRoot.isEmpty { sharedRoot = config.multimediaEventsRoot }
        if localRoot.isEmpty { localRoot = config.localEventsRoot }
        if sheetsCredentialsFile.isEmpty { sheetsCredentialsFile = config.googleSheetsCredentialsFile }
        if sheetsSpreadsheetID.isEmpty { sheetsSpreadsheetID = config.googleSheetsSpreadsheetId }
        if sheetsWorksheetName == "Events" { sheetsWorksheetName = config.googleSheetsWorksheetName }
        if lightroomTemplateDir.isEmpty { lightroomTemplateDir = config.lightroomTemplateDir }
        if premiereTemplate.isEmpty { premiereTemplate = config.premiereTemplate }
    }

    private func save() async {
        await app.saveSettings(
            SettingsPayload(
                multimediaEventsRoot: sharedRoot,
                localEventsRoot: localRoot,
                defaultEventYear: eventYear,
                googleSheetsCredentialsFile: sheetsCredentialsFile,
                googleSheetsSpreadsheetId: sheetsSpreadsheetID,
                googleSheetsWorksheetName: sheetsWorksheetName,
                lightroomTemplateDir: lightroomTemplateDir,
                premiereTemplate: premiereTemplate
            )
        )
    }
}

private extension DateFormatter {
    static let eventDate: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy.MM.dd"
        return formatter
    }()
}
