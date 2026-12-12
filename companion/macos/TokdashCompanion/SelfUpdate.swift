import AppKit
import CryptoKit
import Foundation
import ServiceManagement
import SwiftUI

// MARK: - Signature

/// Detached-signature check for companion update assets.
///
/// Releases are not Developer ID signed or notarized, and a checksum published next to the
/// asset proves nothing about who published it. Every release asset therefore carries an
/// `<asset>.sig`: an ECDSA P-256 / SHA-256 signature, DER-encoded exactly as
/// `openssl dgst -sha256 -sign` writes it, made in the release workflow with a private key
/// held only in a GitHub Actions environment secret. The public half is compiled in below.
///
/// This check is what stands in for Gatekeeper. A file the app downloads itself carries no
/// quarantine attribute, so Gatekeeper never assesses the update; without this signature an
/// asset swapped on GitHub, on the wire, or on disk would be installed and launched
/// unchallenged. Mirrors `SelfUpdate.cs` on Windows and the one-line installers; the key
/// list is generated into all four by `companion/scripts/update_signing.py`.
enum UpdateSignature {
    // BEGIN UPDATE-SIGNING KEYS - generated from companion/update-signing/public-keys.pem by companion/scripts/update_signing.py; do not edit by hand.
    static let trustedPublicKeys: [String] = [
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE+1RYGuX1L2iEYTh+5heTHIbCA5g3LF8pZ+xs3n3kXWXtv6M/UDmIDg4fWuyOi1JjaxAOUBcMh9ut+JL1AOcbrA==",
    ]
    // END UPDATE-SIGNING KEYS

    /// No key compiled in means no self-update: Settings keeps the "View update" link and
    /// never offers Install.
    static var isProvisioned: Bool { !trustedPublicKeys.isEmpty }

    /// A DER ECDSA P-256 signature is at most 72 bytes; anything far outside that is not a
    /// signature and is rejected before any parsing.
    static let maxSignatureBytes = 80

    /// DER prefix of a P-256 SubjectPublicKeyInfo carrying an uncompressed point. Pinning the
    /// exact shape means no other curve or key type is ever accepted.
    private static let p256SpkiPrefix: [UInt8] = [
        0x30, 0x59, 0x30, 0x13, 0x06, 0x07, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x02, 0x01,
        0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07, 0x03, 0x42, 0x00, 0x04,
    ]

    static func isP256PublicKey(_ base64: String) -> Bool {
        guard let der = Data(base64Encoded: base64.trimmingCharacters(in: .whitespacesAndNewlines)) else { return false }
        return der.count == p256SpkiPrefix.count + 64 && Array(der.prefix(p256SpkiPrefix.count)) == p256SpkiPrefix
    }

    /// Streams the file, so a large asset is never held in memory.
    static func sha256(ofFileAt url: URL) throws -> SHA256.Digest {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        while let chunk = try handle.read(upToCount: 1 << 20), !chunk.isEmpty {
            hasher.update(data: chunk)
        }
        return hasher.finalize()
    }

    static func verify(fileAt url: URL, signature: Data, trustedKeys: [String]) -> Bool {
        guard !trustedKeys.isEmpty, (8...maxSignatureBytes).contains(signature.count),
              let digest = try? sha256(ofFileAt: url) else { return false }
        return verify(digest: digest, signature: signature, trustedKeys: trustedKeys)
    }

    /// True when any trusted key verifies the signature. Several keys exist only so a
    /// signing key can be rotated without stranding builds that trust the old one.
    static func verify(digest: SHA256.Digest, signature: Data, trustedKeys: [String]) -> Bool {
        guard (8...maxSignatureBytes).contains(signature.count),
              let parsed = try? P256.Signing.ECDSASignature(derRepresentation: signature) else { return false }
        for key in trustedKeys where isP256PublicKey(key) {
            guard let der = Data(base64Encoded: key.trimmingCharacters(in: .whitespacesAndNewlines)),
                  let publicKey = try? P256.Signing.PublicKey(derRepresentation: der) else { continue }
            if publicKey.isValidSignature(parsed, for: digest) { return true }
        }
        return false
    }
}

// MARK: - Plan (pure)

/// Why this copy cannot install updates itself. `.eligible` means it can. (No case is
/// called `none`: it would read as `Optional.none` wherever an optional is in play.)
enum SelfUpdateBlock: Equatable {
    case eligible
    /// This build carries no update-signing key, so nothing could be verified.
    case notProvisioned
    /// Not an installed app bundle (a development build, say).
    case notInstalledApp
    /// macOS is running the app from a randomized read-only copy (App Translocation).
    case translocated
    /// The folder holding the app is not writable by this user (or is a read-only disk image).
    case readOnlyLocation
}

/// Pure helpers: which asset to fetch, from where, and whether this copy may replace itself.
/// Pinned to the same cases as `SelfUpdate.cs`.
enum SelfUpdatePlan {
    static let bundleIdentifier = "com.tokdash.companion"
    static let signatureSuffix = ".sig"
    /// Generous for a ~10 MB DMG, small enough that a hostile response cannot fill the disk.
    static let maxAssetBytes: Int64 = 400 * 1024 * 1024
    static let backupPrefix = ".TokdashCompanion.update-"

    static func findRelease(_ releases: [GitHubRelease], version: String) -> GitHubRelease? {
        guard UpdateChecker.parseVersion(version) != nil else { return nil }
        let tag = UpdateChecker.tagPrefix + version
        return releases.first { !$0.draft && $0.tagName.trimmingCharacters(in: .whitespacesAndNewlines) == tag }
    }

    /// The macOS asset for `version`, or nil when the release has none that is also signed:
    /// exactly `Tokdash-Companion-<version>-macos-universal[-suffix].dmg`, with its `.sig`
    /// beside it and a plausible size.
    static func selectAsset(_ release: GitHubRelease?, version: String) -> (name: String, size: Int64)? {
        guard let release, UpdateChecker.parseVersion(version) != nil else { return nil }
        let escaped = NSRegularExpression.escapedPattern(for: version)
        guard let pattern = try? NSRegularExpression(pattern: "^Tokdash-Companion-\(escaped)-macos-universal(-[a-z]+)*\\.dmg$") else { return nil }
        let names = Set(release.assets.map(\.name))
        for asset in release.assets.sorted(by: { $0.name < $1.name }) {
            let range = NSRange(asset.name.startIndex..., in: asset.name)
            guard pattern.firstMatch(in: asset.name, range: range) != nil,
                  names.contains(asset.name + signatureSuffix),
                  asset.size > 0, asset.size <= maxAssetBytes else { continue }
            return (asset.name, asset.size)
        }
        return nil
    }

    /// Built from the parsed version and a name that already matched `selectAsset`'s pattern -
    /// never from a URL the API returned.
    static func downloadURL(version: String, assetName: String) -> URL? {
        guard UpdateChecker.parseVersion(version) != nil,
              let escaped = assetName.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else { return nil }
        return URL(string: "https://github.com/JingbiaoMei/Tokdash/releases/download/\(UpdateChecker.tagPrefix)\(version)/\(escaped)")
    }

    static func evaluate(provisioned: Bool, bundlePath: String, isWritable: (String) -> Bool) -> SelfUpdateBlock {
        guard provisioned else { return .notProvisioned }
        guard bundlePath.hasSuffix(".app") else { return .notInstalledApp }
        if bundlePath.contains("/AppTranslocation/") { return .translocated }
        // Xcode products and test hosts: replacing them from a release would wreck a checkout.
        if bundlePath.contains("/DerivedData/") || bundlePath.contains("/Build/Products/") { return .notInstalledApp }
        let parent = (bundlePath as NSString).deletingLastPathComponent
        guard isWritable(parent) else { return .readOnlyLocation }
        return .eligible
    }

    /// True when a bundle's short version is exactly `expected`.
    static func versionMatches(_ actual: String?, _ expected: String) -> Bool {
        guard let actual, let a = UpdateChecker.parseVersion(actual),
              let b = UpdateChecker.parseVersion(expected) else { return false }
        return a == b
    }

    /// Where the new bundle is staged before the swap - and where the old one lands after
    /// it. A hidden sibling, so the swap is a same-volume rename.
    static func stagingURL(for bundle: URL, version: String) -> URL {
        bundle.deletingLastPathComponent().appendingPathComponent("\(backupPrefix)\(version).app", isDirectory: true)
    }

    /// Only ever delete a sibling of the app that carries our staging name.
    static func isStagingURL(_ candidate: URL, for bundle: URL) -> Bool {
        candidate.deletingLastPathComponent().standardizedFileURL.path == bundle.deletingLastPathComponent().standardizedFileURL.path
            && candidate.lastPathComponent.hasPrefix(backupPrefix)
            && candidate.pathExtension == "app"
    }

    /// "14.0" -> true when this Mac runs at least that. An unreadable value is not a reason
    /// to refuse; the relaunch check still catches a build that will not start.
    static func systemSatisfies(_ minimum: String?) -> Bool {
        guard let minimum else { return true }
        let parts = minimum.split(separator: ".").compactMap { Int($0) }
        guard let major = parts.first else { return true }
        let required = OperatingSystemVersion(majorVersion: major,
                                              minorVersion: parts.count > 1 ? parts[1] : 0,
                                              patchVersion: parts.count > 2 ? parts[2] : 0)
        return ProcessInfo.processInfo.isOperatingSystemAtLeast(required)
    }
}

// MARK: - State

enum SelfUpdateError: Error, Equatable {
    case releaseNotFound
    case releaseUnsigned
    case download
    case signature
    case package
    case systemTooOld
    case folder
    case relaunch
}

enum SelfUpdateState: Equatable {
    case idle
    case preparing
    case downloading
    case verifying
    case installing
    case restarting
    case failed(SelfUpdateError)

    var inProgress: Bool {
        switch self {
        case .preparing, .downloading, .verifying, .installing, .restarting: return true
        case .idle, .failed: return false
        }
    }

    var statusText: String? {
        switch self {
        case .idle: return nil
        case .preparing: return L10n.t("self_update_preparing")
        case .downloading: return L10n.t("self_update_downloading")
        case .verifying: return L10n.t("self_update_verifying")
        case .installing: return L10n.t("self_update_installing")
        case .restarting: return L10n.t("self_update_restarting")
        case .failed(let error): return L10n.t("self_update_failed", Self.errorText(error))
        }
    }

    static func errorText(_ error: SelfUpdateError) -> String {
        switch error {
        case .releaseNotFound: return L10n.t("self_update_err_not_found")
        case .releaseUnsigned: return L10n.t("self_update_err_unsigned")
        case .download: return L10n.t("self_update_err_download")
        case .signature: return L10n.t("self_update_err_signature")
        case .package: return L10n.t("self_update_err_package")
        case .systemTooOld: return L10n.t("self_update_err_os")
        case .folder: return L10n.t("self_update_err_folder")
        case .relaunch: return L10n.t("self_update_err_relaunch")
        }
    }
}

// MARK: - Network

protocol SelfUpdateDownloading: Sendable {
    func fetchReleases() async throws -> [GitHubRelease]
    func download(_ url: URL, to destination: URL, maxBytes: Int64) async throws
}

/// Release list through the existing check client; asset downloads through an ephemeral
/// session that refuses any redirect off HTTPS (github.com hands the file to its CDN).
final class GitHubAssetDownloader: NSObject, SelfUpdateDownloading, URLSessionTaskDelegate, @unchecked Sendable {
    private let releases = GitHubReleasesClient()
    private let session: URLSession

    override init() {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 60
        config.timeoutIntervalForResource = 600
        config.waitsForConnectivity = false
        session = URLSession(configuration: config)
        super.init()
    }

    func fetchReleases() async throws -> [GitHubRelease] {
        do { return try await releases.fetchReleases() } catch { throw SelfUpdateError.download }
    }

    func download(_ url: URL, to destination: URL, maxBytes: Int64) async throws {
        guard url.scheme == "https" else { throw SelfUpdateError.download }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        request.setValue("TokdashCompanion/\(CompanionStore.currentVersion)", forHTTPHeaderField: "User-Agent")
        request.setValue("application/octet-stream", forHTTPHeaderField: "Accept")
        let temp: URL
        let response: URLResponse
        do { (temp, response) = try await session.download(for: request, delegate: self) } catch { throw SelfUpdateError.download }
        defer { try? FileManager.default.removeItem(at: temp) }
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode),
              http.url?.scheme == "https" else { throw SelfUpdateError.download }
        let size = (try? FileManager.default.attributesOfItem(atPath: temp.path)[.size] as? NSNumber)?.int64Value ?? -1
        guard size >= 0, size <= maxBytes else { throw SelfUpdateError.download }
        do {
            try? FileManager.default.removeItem(at: destination)
            try FileManager.default.moveItem(at: temp, to: destination)
        } catch {
            throw SelfUpdateError.download
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest) async -> URLRequest? {
        request.url?.scheme == "https" ? request : nil
    }
}

// MARK: - Installer

/// Written before the swap and removed once the update is finalized or rolled back. A crash
/// in between leaves it behind, and the next start of whichever version is in place uses it
/// to finish the job (`SelfUpdateInstaller.recoverOrFinalize`).
struct PendingSelfUpdate: Codable, Equatable {
    var version: String
    var appPath: String
    var stagingPath: String
}

enum SelfUpdateRecovery: Equatable { case nothingPending, finalized, rolledBack }

/// Download, verify, stage, swap, hand off, and roll back.
///
/// The sequence never leaves the user without a working app:
/// 1. The DMG and its `.sig` are downloaded into ~/Library/Caches; the signature is checked
///    before the image is mounted. The app inside must carry our bundle identifier, the
///    offered version, and a minimum macOS this Mac meets.
/// 2. It is copied next to the installed app as a hidden `.TokdashCompanion.update-X.app`,
///    then the two are exchanged in one atomic `renamex_np(RENAME_SWAP)`: there is no
///    instant at which the app path is empty. Afterwards the hidden name holds the old app.
/// 3. The new app is launched as a second instance with
///    `--tokdash-update-handoff <pid> <token>`. It writes a ready marker and waits for this
///    process to exit. If no marker arrives in time, the new instance is terminated, the two
///    bundles are swapped back, and the running version stays.
///
/// Settings live in ~/Library/Application Support and are never touched; launch at login
/// is re-registered by the new version if the swap cost the registration. The handoff flag
/// and marker location are a contract between consecutive versions and must not change.
final class SelfUpdateInstaller: @unchecked Sendable {
    static let handoffFlag = "--tokdash-update-handoff"

    /// Test seam: redirects the per-user state folder. Nil in production.
    nonisolated(unsafe) static var stateDirOverride: URL?

    static var stateDir: URL {
        if let stateDirOverride { return stateDirOverride }
        let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSTemporaryDirectory())
        return caches.appendingPathComponent("TokdashCompanion/Updates", isDirectory: true)
    }

    static var pendingURL: URL { stateDir.appendingPathComponent("pending.json") }

    static func markerURL(token: String) -> URL { stateDir.appendingPathComponent("ready-\(token)") }

    let downloader: SelfUpdateDownloading
    var trustedKeys: [String] = UpdateSignature.trustedPublicKeys
    var handoffTimeout: TimeInterval = 30
    /// Test seam: replaces launching the new bundle (tests cannot start a second app).
    var handOffOverride: (@MainActor (URL) async -> Bool)?

    init(downloader: SelfUpdateDownloading) {
        self.downloader = downloader
    }

    /// Install `version` over the bundle at `bundleURL`. Returns once the new version has
    /// confirmed it started; the caller then quits. Throws `SelfUpdateError` on any failure,
    /// with the running app in place.
    @MainActor
    func install(version: String, bundleURL: URL, progress: @escaping @MainActor (SelfUpdateState) -> Void) async throws {
        progress(.preparing)
        let releases = try await downloader.fetchReleases()
        guard let release = SelfUpdatePlan.findRelease(releases, version: version) else { throw SelfUpdateError.releaseNotFound }
        guard let asset = SelfUpdatePlan.selectAsset(release, version: version),
              let assetURL = SelfUpdatePlan.downloadURL(version: version, assetName: asset.name),
              let signatureURL = SelfUpdatePlan.downloadURL(version: version, assetName: asset.name + SelfUpdatePlan.signatureSuffix)
        else { throw SelfUpdateError.releaseUnsigned }

        let fm = FileManager.default
        let work = Self.stateDir.appendingPathComponent(version, isDirectory: true)
        try? fm.removeItem(at: work)
        do { try fm.createDirectory(at: work, withIntermediateDirectories: true) } catch { throw SelfUpdateError.folder }
        defer { try? fm.removeItem(at: work) }

        progress(.downloading)
        let dmg = work.appendingPathComponent(asset.name)
        let signature = work.appendingPathComponent(asset.name + SelfUpdatePlan.signatureSuffix)
        try await downloader.download(signatureURL, to: signature, maxBytes: Int64(UpdateSignature.maxSignatureBytes))
        try await downloader.download(assetURL, to: dmg, maxBytes: SelfUpdatePlan.maxAssetBytes)

        progress(.verifying)
        let keys = trustedKeys
        let verified = await Task.detached {
            guard let sig = try? Data(contentsOf: signature) else { return false }
            return UpdateSignature.verify(fileAt: dmg, signature: sig, trustedKeys: keys)
        }.value
        guard verified else { throw SelfUpdateError.signature }

        progress(.installing)
        let staging = SelfUpdatePlan.stagingURL(for: bundleURL, version: version)
        try await Self.stage(dmg: dmg, work: work, into: staging, version: version)

        let pending = PendingSelfUpdate(version: version, appPath: bundleURL.path, stagingPath: staging.path)
        do { try Self.writePending(pending) } catch {
            try? fm.removeItem(at: staging)
            throw SelfUpdateError.folder
        }
        do {
            try Self.swapItems(staging, bundleURL)
        } catch {
            try? fm.removeItem(at: staging)
            Self.deletePending()
            throw SelfUpdateError.folder
        }

        progress(.restarting)
        let started: Bool
        if let handOffOverride {
            started = await handOffOverride(bundleURL)
        } else {
            started = await handOff(to: bundleURL)
        }
        if started { return }

        // The new version did not start: put the old bundle back under the real name.
        do { try Self.swapItems(staging, bundleURL) } catch {
            // Leave the pending record: the next start of either version finishes the job.
            throw SelfUpdateError.relaunch
        }
        try? fm.removeItem(at: staging)
        Self.deletePending()
        throw SelfUpdateError.relaunch
    }

    /// Mount read-only, check the bundle inside, copy it to `staging`, detach. The image is
    /// always detached before returning, so the work folder can be deleted afterwards.
    private static func stage(dmg: URL, work: URL, into staging: URL, version: String) async throws {
        let fm = FileManager.default
        let mount = work.appendingPathComponent("mnt", isDirectory: true)
        try? fm.createDirectory(at: mount, withIntermediateDirectories: true)
        let attached = await runTool("/usr/bin/hdiutil", ["attach", "-nobrowse", "-readonly", "-noautoopen",
                                                          "-mountpoint", mount.path, dmg.path])
        guard attached == 0 else { throw SelfUpdateError.package }
        var failure: Error?
        do {
            let source = mount.appendingPathComponent("TokdashCompanion.app", isDirectory: true)
            try validateBundle(source, version: version)
            try? fm.removeItem(at: staging)
            guard await runTool("/usr/bin/ditto", [source.path, staging.path]) == 0 else { throw SelfUpdateError.folder }
            try validateBundle(staging, version: version)
        } catch {
            failure = error
        }
        _ = await runTool("/usr/bin/hdiutil", ["detach", mount.path, "-force", "-quiet"])
        if let failure {
            try? fm.removeItem(at: staging)
            throw failure
        }
    }

    static func validateBundle(_ bundle: URL, version: String) throws {
        let info = bundle.appendingPathComponent("Contents/Info.plist")
        guard let data = try? Data(contentsOf: info),
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              plist["CFBundleIdentifier"] as? String == SelfUpdatePlan.bundleIdentifier,
              SelfUpdatePlan.versionMatches(plist["CFBundleShortVersionString"] as? String, version),
              let executable = plist["CFBundleExecutable"] as? String,
              FileManager.default.isExecutableFile(atPath: bundle.appendingPathComponent("Contents/MacOS/\(executable)").path)
        else { throw SelfUpdateError.package }
        guard SelfUpdatePlan.systemSatisfies(plist["LSMinimumSystemVersion"] as? String) else { throw SelfUpdateError.systemTooOld }
    }

    /// Exchange two directory entries. `renamex_np(RENAME_SWAP)` makes it a single atomic
    /// step on APFS; a volume without swap support falls back to three renames that undo
    /// themselves on failure.
    static func swapItems(_ a: URL, _ b: URL) throws {
        let renameSwap: UInt32 = 0x0000_0002 // RENAME_SWAP from <stdio.h>
        if renamex_np(a.path, b.path, renameSwap) == 0 { return }
        let swapError = errno
        guard swapError == ENOTSUP || swapError == EINVAL else {
            throw CocoaError(.fileWriteUnknown, userInfo: [NSUnderlyingErrorKey: POSIXError(POSIXErrorCode(rawValue: swapError) ?? .EIO)])
        }
        let fm = FileManager.default
        let aside = b.deletingLastPathComponent().appendingPathComponent(".TokdashCompanion.swap-\(UUID().uuidString)")
        try fm.moveItem(at: b, to: aside)
        do {
            try fm.moveItem(at: a, to: b)
        } catch {
            try? fm.moveItem(at: aside, to: b)
            throw error
        }
        do {
            try fm.moveItem(at: aside, to: a)
        } catch {
            // b already holds a's content; try to restore both rather than strand `aside`.
            try? fm.moveItem(at: b, to: a)
            try? fm.moveItem(at: aside, to: b)
            throw error
        }
    }

    /// Launch the new bundle as a second instance and wait for its ready marker.
    @MainActor
    private func handOff(to bundleURL: URL) async -> Bool {
        let token = Self.randomToken()
        let marker = Self.markerURL(token: token)
        try? FileManager.default.removeItem(at: marker)
        let config = NSWorkspace.OpenConfiguration()
        config.createsNewApplicationInstance = true
        config.activates = false
        config.addsToRecentItems = false
        config.arguments = [Self.handoffFlag, String(ProcessInfo.processInfo.processIdentifier), token]
        let launched: NSRunningApplication?
        do { launched = try await NSWorkspace.shared.openApplication(at: bundleURL, configuration: config) } catch { launched = nil }
        guard let launched else { return false }
        let deadline = Date().addingTimeInterval(handoffTimeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: marker.path) {
                try? FileManager.default.removeItem(at: marker)
                return true
            }
            if launched.isTerminated { break }
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        if FileManager.default.fileExists(atPath: marker.path) {
            try? FileManager.default.removeItem(at: marker)
            return true
        }
        launched.forceTerminate()
        for _ in 0..<25 where !launched.isTerminated {
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        return false
    }

    /// 32 lowercase hex characters (a random UUID without its dashes).
    static func randomToken() -> String {
        UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    }

    // MARK: Startup side

    /// Parse `--tokdash-update-handoff <pid> <token>`. The token is the only thing that
    /// reaches a path, and it must be 32 lowercase hex characters.
    static func parseHandoff(_ arguments: [String]) -> (pid: pid_t, token: String)? {
        guard let index = arguments.firstIndex(of: handoffFlag), index + 2 < arguments.count,
              let pid = Int32(arguments[index + 1]), pid > 0 else { return nil }
        let token = arguments[index + 2]
        guard token.count == 32, token.allSatisfy({ ("0"..."9").contains($0) || ("a"..."f").contains($0) }) else { return nil }
        return (pid, token)
    }

    /// New-version side of the handoff, run from `App.init` before any scene exists: confirm
    /// we started, then wait for the old instance to exit so only one menu-bar item remains.
    static func completeHandoff(oldPid: pid_t, token: String, wait: TimeInterval) {
        try? FileManager.default.createDirectory(at: stateDir, withIntermediateDirectories: true)
        try? Data(String(ProcessInfo.processInfo.processIdentifier).utf8).write(to: markerURL(token: token))
        // Guard against PID reuse: only wait on a process that is actually the companion.
        guard NSRunningApplication(processIdentifier: oldPid)?.bundleIdentifier == SelfUpdatePlan.bundleIdentifier else { return }
        let deadline = Date().addingTimeInterval(wait)
        while Date() < deadline, kill(oldPid, 0) == 0 {
            usleep(100_000)
        }
    }

    /// Run once per start. If a pending record names this bundle: when the running version is
    /// the one it installed, delete the old copy; otherwise the update did not take, so delete
    /// the staged copy. Returns `.finalized` exactly when this launch completed an update.
    static func recoverOrFinalize(currentVersion: String, bundleURL: URL) -> SelfUpdateRecovery {
        guard let pending = readPending() else { return .nothingPending }
        let fm = FileManager.default
        guard URL(fileURLWithPath: pending.appPath).standardizedFileURL.path == bundleURL.standardizedFileURL.path else {
            if !fm.fileExists(atPath: pending.appPath) { deletePending() }
            return .nothingPending
        }
        let staging = URL(fileURLWithPath: pending.stagingPath, isDirectory: true)
        if SelfUpdatePlan.isStagingURL(staging, for: bundleURL) {
            try? fm.removeItem(at: staging)
        }
        try? fm.removeItem(at: stateDir.appendingPathComponent(pending.version, isDirectory: true))
        deletePending()
        return SelfUpdatePlan.versionMatches(currentVersion, pending.version) ? .finalized : .rolledBack
    }

    static func readPending() -> PendingSelfUpdate? {
        guard let data = try? Data(contentsOf: pendingURL) else { return nil }
        return try? JSONDecoder().decode(PendingSelfUpdate.self, from: data)
    }

    static func writePending(_ pending: PendingSelfUpdate) throws {
        try FileManager.default.createDirectory(at: stateDir, withIntermediateDirectories: true)
        try JSONEncoder().encode(pending).write(to: pendingURL, options: .atomic)
    }

    static func deletePending() {
        try? FileManager.default.removeItem(at: pendingURL)
    }

    /// Run a system tool and return its exit status (-1 if it could not start or timed out).
    static func runTool(_ path: String, _ arguments: [String], timeout: TimeInterval = 120) async -> Int32 {
        await withCheckedContinuation { (continuation: CheckedContinuation<Int32, Never>) in
            let process = Process()
            process.executableURL = URL(fileURLWithPath: path)
            process.arguments = arguments
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            process.terminationHandler = { finished in
                continuation.resume(returning: finished.terminationReason == .exit ? finished.terminationStatus : -1)
            }
            do {
                try process.run()
            } catch {
                process.terminationHandler = nil
                continuation.resume(returning: -1)
                return
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                if process.isRunning { process.terminate() }
            }
        }
    }
}

// MARK: - Controller

/// Companion self-update state, separate from the update CHECK (in `CompanionStore`) and
/// from anything about the Tokdash server. The check says a newer companion exists; this
/// installs it, only when the user clicks Install.
@MainActor
final class SelfUpdateController: ObservableObject {
    static let shared = SelfUpdateController()

    @Published private(set) var state: SelfUpdateState = .idle
    private var installer: SelfUpdateInstaller?
    private var cachedBlock: SelfUpdateBlock?

    init(installer: SelfUpdateInstaller? = nil) {
        self.installer = installer
    }

    /// Why this copy cannot replace itself, or `.eligible`. Evaluated once per process; the
    /// answer cannot change while the app runs from the same place.
    var block: SelfUpdateBlock {
        if let cachedBlock { return cachedBlock }
        let evaluated = SelfUpdatePlan.evaluate(
            provisioned: UpdateSignature.isProvisioned,
            bundlePath: Bundle.main.bundleURL.standardizedFileURL.path,
            isWritable: { FileManager.default.isWritableFile(atPath: $0) })
        cachedBlock = evaluated
        return evaluated
    }

    internal func setBlockForTesting(_ block: SelfUpdateBlock?) { cachedBlock = block }

    func canInstall(version: String?) -> Bool {
        version != nil && block == .eligible && !state.inProgress
    }

    /// Download, verify, and install `version`, then quit so the new version takes over.
    /// Any failure leaves the running version in place and says why.
    func install(version: String) async {
        guard canInstall(version: version) else { return }
        let installer = self.installer ?? SelfUpdateInstaller(downloader: GitHubAssetDownloader())
        self.installer = installer
        state = .preparing
        do {
            try await installer.install(version: version, bundleURL: Bundle.main.bundleURL) { [weak self] next in
                guard let self, self.state.inProgress else { return }
                self.state = next
            }
            state = .restarting
            NSApp.terminate(nil)
        } catch let error as SelfUpdateError {
            NSLog("Tokdash Companion self-update failed: %@", String(describing: error))
            state = .failed(error)
        } catch {
            NSLog("Tokdash Companion self-update failed: %@", String(describing: error))
            state = .failed(.download)
        }
    }

    /// Caption explaining why Install is not offered, or nil when it is (or when the reason
    /// needs no explanation: an unprovisioned build simply keeps the browser link).
    var blockText: String? {
        switch block {
        case .translocated, .readOnlyLocation: return L10n.t("self_update_block_location")
        case .notInstalledApp: return L10n.t("self_update_block_dev")
        case .eligible, .notProvisioned: return nil
        }
    }

    /// Called from `App.init` on every launch, before the store exists: complete a handoff
    /// if the previous version started us, then finish or undo any interrupted update.
    /// Returns true when this launch completed an update.
    nonisolated static func handleLaunch(arguments: [String]) -> Bool {
        if let handoff = SelfUpdateInstaller.parseHandoff(arguments) {
            SelfUpdateInstaller.completeHandoff(oldPid: handoff.pid, token: handoff.token, wait: 15)
        }
        let outcome = SelfUpdateInstaller.recoverOrFinalize(currentVersion: CompanionStore.currentVersion,
                                                            bundleURL: Bundle.main.bundleURL)
        if outcome != .nothingPending { NSLog("Tokdash Companion self-update: %@", String(describing: outcome)) }
        return outcome == .finalized
    }
}

extension CompanionStore {
    /// Replacing the bundle can cost the SMAppService login-item registration (it is tied
    /// to the app's code signature, and an unsigned build's changes with every release).
    /// After a completed self-update, re-register when settings say it should be on.
    func reconcileLaunchAtLoginAfterSelfUpdate() {
        guard settings.launchAtLogin else { return }
        let service = SMAppService.mainApp
        guard service.status != .enabled, service.status != .requiresApproval else { return }
        do { try service.register() } catch {
            NSLog("Tokdash Companion: could not restore launch at login after update: %@", String(describing: error))
        }
    }
}

// MARK: - Settings view

/// Install button and caption for the Settings "Updates" section. Shown only when a newer
/// companion is available; offers Install only when this copy can verify and replace itself.
struct SelfUpdateControls: View {
    let version: String
    /// Injected by the Settings scene (`TokdashCompanionApp`), like the store.
    @EnvironmentObject var controller: SelfUpdateController

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if controller.canInstall(version: version) || controller.state.inProgress {
                HStack(spacing: 8) {
                    Button(L10n.t("self_update_install")) {
                        Task { await controller.install(version: version) }
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(!controller.canInstall(version: version))
                    if controller.state.inProgress { ProgressView().controlSize(.small) }
                }
            }
            if let text = caption {
                Text(text)
                    .font(.caption)
                    .foregroundStyle(isFailure ? Color.red : Color.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var isFailure: Bool {
        if case .failed = controller.state { return true }
        return false
    }

    private var caption: String? {
        if let text = controller.state.statusText { return text }
        return controller.canInstall(version: version) ? L10n.t("self_update_hint") : controller.blockText
    }
}
