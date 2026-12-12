import CryptoKit
import Foundation
import XCTest
@testable import TokdashCompanion

/// Companion self-update: signature verification (against the openssl-made vector the
/// release workflow's format is pinned to), asset selection, eligibility, the atomic swap,
/// crash recovery, and the install flow end to end up to the relaunch - which is faked,
/// since a test cannot start a second copy of the app. Pinned to the same cases as
/// `SelfUpdateTests.cs` on Windows.
final class SelfUpdateTests: XCTestCase {

    override class func setUp() {
        super.setUp()
        TestSettings.install()
    }

    private var temp: URL!

    override func setUpWithError() throws {
        temp = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("SelfUpdateTests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: temp, withIntermediateDirectories: true)
        SelfUpdateInstaller.stateDirOverride = temp.appendingPathComponent("state", isDirectory: true)
    }

    override func tearDownWithError() throws {
        SelfUpdateInstaller.stateDirOverride = nil
        try? FileManager.default.removeItem(at: temp)
    }

    // MARK: - Shared test vector (openssl dgst -sha256 -sign, TEST-ONLY key)

    private struct Vector: Decodable {
        let public_key_spki_b64: String
        let message_b64: String
        let signature_der_b64: String
    }

    private func vector() throws -> (key: String, message: Data, signature: Data) {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("update-signing/test-vector.json")
        let v = try JSONDecoder().decode(Vector.self, from: Data(contentsOf: url))
        return (v.public_key_spki_b64,
                try XCTUnwrap(Data(base64Encoded: v.message_b64)),
                try XCTUnwrap(Data(base64Encoded: v.signature_der_b64)))
    }

    func testOpensslSignatureVectorVerifies() throws {
        let v = try vector()
        let file = temp.appendingPathComponent("message.bin")
        try v.message.write(to: file)
        XCTAssertTrue(UpdateSignature.isP256PublicKey(v.key))
        XCTAssertTrue(UpdateSignature.verify(fileAt: file, signature: v.signature, trustedKeys: [v.key]))
        // Rotation: any trusted key may verify.
        let other = P256.Signing.PrivateKey().publicKey.derRepresentation.base64EncodedString()
        XCTAssertTrue(UpdateSignature.verify(fileAt: file, signature: v.signature, trustedKeys: [other, v.key]))
    }

    func testTamperedFileSignatureOrKeyFails() throws {
        let v = try vector()
        let file = temp.appendingPathComponent("message.bin")
        var tampered = v.message
        tampered[0] ^= 0x01
        try tampered.write(to: file)
        XCTAssertFalse(UpdateSignature.verify(fileAt: file, signature: v.signature, trustedKeys: [v.key]))

        try v.message.write(to: file, options: .atomic)
        var badSig = v.signature
        badSig[badSig.count - 1] ^= 0x01
        XCTAssertFalse(UpdateSignature.verify(fileAt: file, signature: badSig, trustedKeys: [v.key]))
        let wrongKey = P256.Signing.PrivateKey().publicKey.derRepresentation.base64EncodedString()
        XCTAssertFalse(UpdateSignature.verify(fileAt: file, signature: v.signature, trustedKeys: [wrongKey]))
        XCTAssertFalse(UpdateSignature.verify(fileAt: file, signature: v.signature, trustedKeys: []),
                       "no trusted key means nothing verifies")
        XCTAssertFalse(UpdateSignature.verify(fileAt: file, signature: Data(), trustedKeys: [v.key]))
        XCTAssertFalse(UpdateSignature.verify(fileAt: file, signature: Data(repeating: 0x30, count: 200), trustedKeys: [v.key]))
    }

    func testOnlyP256KeysAreAccepted() throws {
        XCTAssertTrue(UpdateSignature.isP256PublicKey(P256.Signing.PrivateKey().publicKey.derRepresentation.base64EncodedString()))
        XCTAssertFalse(UpdateSignature.isP256PublicKey(P384.Signing.PrivateKey().publicKey.derRepresentation.base64EncodedString()))
        XCTAssertFalse(UpdateSignature.isP256PublicKey("not base64!"))
        XCTAssertFalse(UpdateSignature.isP256PublicKey(""))
    }

    func testCryptoKitSignedFileVerifiesAndProductionHasNoTestKey() throws {
        let key = P256.Signing.PrivateKey()
        let file = temp.appendingPathComponent("asset.dmg")
        let payload = Data((0..<300_000).map { UInt8($0 % 251) })
        try payload.write(to: file)
        let signature = try key.signature(for: payload).derRepresentation
        let pub = key.publicKey.derRepresentation.base64EncodedString()
        XCTAssertTrue(UpdateSignature.verify(fileAt: file, signature: signature, trustedKeys: [pub]))
        // The shipped list holds only real keys (or none yet), never the vector's test key.
        let v = try vector()
        XCTAssertFalse(UpdateSignature.trustedPublicKeys.contains(v.key))
        XCTAssertTrue(UpdateSignature.trustedPublicKeys.allSatisfy(UpdateSignature.isP256PublicKey))
    }

    // MARK: - Asset selection

    private func asset(_ name: String, _ size: Int64 = 10_000_000) -> GitHubReleaseAsset {
        GitHubReleaseAsset(name: name, size: size)
    }

    func testSelectAssetNeedsTheExactPlatformNameAndItsSignature() {
        let signed = GitHubRelease(tagName: "companion-v1.2.0", assets: [
            asset("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip"),
            asset("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip.sig", 71),
            asset("Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg"),
            asset("Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg.sig", 71),
            asset("SHA256SUMS", 200),
        ])
        XCTAssertEqual(SelfUpdatePlan.selectAsset(signed, version: "1.2.0")?.name,
                       "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg")
        // A later signed build drops the suffix; still matched.
        let plain = GitHubRelease(tagName: "companion-v1.3.0", assets: [
            asset("Tokdash-Companion-1.3.0-macos-universal.dmg"),
            asset("Tokdash-Companion-1.3.0-macos-universal.dmg.sig", 71),
        ])
        XCTAssertEqual(SelfUpdatePlan.selectAsset(plain, version: "1.3.0")?.name, "Tokdash-Companion-1.3.0-macos-universal.dmg")
        // No signature: not installable (releases before signing).
        let unsigned = GitHubRelease(tagName: "companion-v1.1.0", assets: [asset("Tokdash-Companion-1.1.0-macos-universal-unsigned.dmg")])
        XCTAssertNil(SelfUpdatePlan.selectAsset(unsigned, version: "1.1.0"))
        // Version mismatch, lookalikes, absurd sizes.
        XCTAssertNil(SelfUpdatePlan.selectAsset(signed, version: "1.2.1"))
        let lookalike = GitHubRelease(tagName: "companion-v1.2.0", assets: [
            asset("Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg.exe"),
            asset("Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg.exe.sig"),
            asset("../Tokdash-Companion-1.2.0-macos-universal.dmg"),
            asset("../Tokdash-Companion-1.2.0-macos-universal.dmg.sig"),
        ])
        XCTAssertNil(SelfUpdatePlan.selectAsset(lookalike, version: "1.2.0"))
        let huge = GitHubRelease(tagName: "companion-v1.2.0", assets: [
            asset("Tokdash-Companion-1.2.0-macos-universal.dmg", SelfUpdatePlan.maxAssetBytes + 1),
            asset("Tokdash-Companion-1.2.0-macos-universal.dmg.sig", 71),
        ])
        XCTAssertNil(SelfUpdatePlan.selectAsset(huge, version: "1.2.0"))
        XCTAssertNil(SelfUpdatePlan.selectAsset(signed, version: "1.2"))
    }

    func testFindReleaseIsExactAndSkipsDrafts() {
        let releases = [
            GitHubRelease(tagName: "v1.2.0"),
            GitHubRelease(tagName: "companion-v1.2.0", draft: true),
            GitHubRelease(tagName: "companion-v1.2.0"),
            GitHubRelease(tagName: "companion-v1.2.01"),
        ]
        XCTAssertEqual(SelfUpdatePlan.findRelease(releases, version: "1.2.0"), GitHubRelease(tagName: "companion-v1.2.0"))
        XCTAssertNil(SelfUpdatePlan.findRelease(releases, version: "1.3.0"))
    }

    func testDownloadURLIsBuiltFromTheVersionNotTheAPI() {
        XCTAssertEqual(SelfUpdatePlan.downloadURL(version: "1.2.0", assetName: "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg")?.absoluteString,
                       "https://github.com/JingbiaoMei/Tokdash/releases/download/companion-v1.2.0/Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg")
        XCTAssertNil(SelfUpdatePlan.downloadURL(version: "1.2", assetName: "x.dmg"))
    }

    func testReleaseAssetsDecodeAdditively() throws {
        let json = Data("""
        [{"tag_name": "companion-v1.2.0", "assets": [{"name": "a.dmg", "size": 12, "browser_download_url": "https://x"}]},
         {"tag_name": "companion-v1.1.0"},
         {"tag_name": "companion-v1.0.0", "assets": "garbage"}]
        """.utf8)
        let releases = try JSONDecoder().decode([GitHubRelease].self, from: json)
        XCTAssertEqual(releases[0].assets, [GitHubReleaseAsset(name: "a.dmg", size: 12)])
        XCTAssertEqual(releases[1].assets, [])
        XCTAssertEqual(releases[2].assets, [], "a malformed asset list costs only that list")
    }

    // MARK: - Eligibility

    func testEvaluateBlocksEverythingButAWritableInstalledApp() {
        let writable: (String) -> Bool = { _ in true }
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: false, bundlePath: "/Applications/TokdashCompanion.app", isWritable: writable), .notProvisioned)
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: true, bundlePath: "/Applications/TokdashCompanion.app", isWritable: writable), .eligible)
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: true, bundlePath: "/Users/me/Applications/TokdashCompanion.app", isWritable: writable), .eligible)
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: true,
                                               bundlePath: "/private/var/folders/x/T/AppTranslocation/ABC/d/TokdashCompanion.app",
                                               isWritable: writable), .translocated)
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: true,
                                               bundlePath: "/Users/me/Library/Developer/Xcode/DerivedData/T/Build/Products/Debug/TokdashCompanion.app",
                                               isWritable: writable), .notInstalledApp)
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: true, bundlePath: "/usr/local/bin/tokdash", isWritable: writable), .notInstalledApp)
        XCTAssertEqual(SelfUpdatePlan.evaluate(provisioned: true, bundlePath: "/Volumes/Tokdash Companion/TokdashCompanion.app",
                                               isWritable: { _ in false }), .readOnlyLocation)
    }

    func testVersionMatchingIsExact() {
        XCTAssertTrue(SelfUpdatePlan.versionMatches("1.2.0", "1.2.0"))
        XCTAssertFalse(SelfUpdatePlan.versionMatches("1.2.1", "1.2.0"))
        XCTAssertFalse(SelfUpdatePlan.versionMatches(nil, "1.2.0"))
        XCTAssertFalse(SelfUpdatePlan.versionMatches("1.2", "1.2.0"))
    }

    func testHandoffArgumentsAreStrict() {
        let token = String(repeating: "a", count: 32)
        XCTAssertEqual(SelfUpdateInstaller.parseHandoff(["app", SelfUpdateInstaller.handoffFlag, "123", token])?.pid, 123)
        XCTAssertNil(SelfUpdateInstaller.parseHandoff(["app"]))
        XCTAssertNil(SelfUpdateInstaller.parseHandoff(["app", SelfUpdateInstaller.handoffFlag, "123"]))
        XCTAssertNil(SelfUpdateInstaller.parseHandoff(["app", SelfUpdateInstaller.handoffFlag, "-1", token]))
        XCTAssertNil(SelfUpdateInstaller.parseHandoff(["app", SelfUpdateInstaller.handoffFlag, "123", "../../etc/passwd"]))
        XCTAssertNil(SelfUpdateInstaller.parseHandoff(["app", SelfUpdateInstaller.handoffFlag, "123", String(repeating: "A", count: 32)]))
        XCTAssertEqual(SelfUpdateInstaller.randomToken().count, 32)
        XCTAssertNotNil(SelfUpdateInstaller.parseHandoff(["app", SelfUpdateInstaller.handoffFlag, "1", SelfUpdateInstaller.randomToken()]))
    }

    // MARK: - Swap and recovery

    private func makeBundle(at url: URL, version: String, identifier: String = SelfUpdatePlan.bundleIdentifier) throws {
        let fm = FileManager.default
        let macos = url.appendingPathComponent("Contents/MacOS", isDirectory: true)
        try fm.createDirectory(at: macos, withIntermediateDirectories: true)
        let plist: [String: Any] = [
            "CFBundleIdentifier": identifier,
            "CFBundleShortVersionString": version,
            "CFBundleExecutable": "TokdashCompanion",
            "LSMinimumSystemVersion": "14.0",
        ]
        let data = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
        try data.write(to: url.appendingPathComponent("Contents/Info.plist"))
        let exe = macos.appendingPathComponent("TokdashCompanion")
        try Data("#!/bin/sh\nexit 0\n".utf8).write(to: exe)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: exe.path)
    }

    private func bundleVersion(_ url: URL) -> String? {
        guard let data = try? Data(contentsOf: url.appendingPathComponent("Contents/Info.plist")),
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any] else { return nil }
        return plist["CFBundleShortVersionString"] as? String
    }

    func testSwapExchangesBothBundles() throws {
        let a = temp.appendingPathComponent("A.app"), b = temp.appendingPathComponent("B.app")
        try makeBundle(at: a, version: "2.0.0")
        try makeBundle(at: b, version: "1.0.0")
        try SelfUpdateInstaller.swapItems(a, b)
        XCTAssertEqual(bundleVersion(a), "1.0.0")
        XCTAssertEqual(bundleVersion(b), "2.0.0")
        try SelfUpdateInstaller.swapItems(a, b)
        XCTAssertEqual(bundleVersion(a), "2.0.0")
        XCTAssertEqual(bundleVersion(b), "1.0.0")
    }

    func testValidateBundleChecksIdentityVersionAndExecutable() throws {
        let good = temp.appendingPathComponent("good.app")
        try makeBundle(at: good, version: "1.2.0")
        XCTAssertNoThrow(try SelfUpdateInstaller.validateBundle(good, version: "1.2.0"))
        XCTAssertThrowsError(try SelfUpdateInstaller.validateBundle(good, version: "1.2.1"))
        let foreign = temp.appendingPathComponent("foreign.app")
        try makeBundle(at: foreign, version: "1.2.0", identifier: "com.example.other")
        XCTAssertThrowsError(try SelfUpdateInstaller.validateBundle(foreign, version: "1.2.0"))
        XCTAssertThrowsError(try SelfUpdateInstaller.validateBundle(temp.appendingPathComponent("missing.app"), version: "1.2.0"))
    }

    func testRecoveryFinalizesOrRollsBackOnlyItsOwnBundle() throws {
        let apps = temp.appendingPathComponent("Applications", isDirectory: true)
        let app = apps.appendingPathComponent("TokdashCompanion.app")
        let staging = SelfUpdatePlan.stagingURL(for: app, version: "1.2.0")
        try makeBundle(at: app, version: "1.2.0")
        try makeBundle(at: staging, version: "1.1.0")
        try SelfUpdateInstaller.writePending(PendingSelfUpdate(version: "1.2.0", appPath: app.path, stagingPath: staging.path))

        // A different copy's record is left alone while that copy exists.
        let elsewhere = temp.appendingPathComponent("Elsewhere/TokdashCompanion.app")
        XCTAssertEqual(SelfUpdateInstaller.recoverOrFinalize(currentVersion: "1.2.0", bundleURL: elsewhere), .nothingPending)
        XCTAssertNotNil(SelfUpdateInstaller.readPending())

        XCTAssertEqual(SelfUpdateInstaller.recoverOrFinalize(currentVersion: "1.2.0", bundleURL: app), .finalized)
        XCTAssertFalse(FileManager.default.fileExists(atPath: staging.path), "the old copy is removed once the new one runs")
        XCTAssertNil(SelfUpdateInstaller.readPending())
        XCTAssertEqual(bundleVersion(app), "1.2.0")

        // Old version still running: the staged/failed copy goes, the app stays.
        try makeBundle(at: staging, version: "1.2.0")
        try SelfUpdateInstaller.writePending(PendingSelfUpdate(version: "1.3.0", appPath: app.path, stagingPath: staging.path))
        XCTAssertEqual(SelfUpdateInstaller.recoverOrFinalize(currentVersion: "1.2.0", bundleURL: app), .rolledBack)
        XCTAssertFalse(FileManager.default.fileExists(atPath: staging.path))
        XCTAssertEqual(bundleVersion(app), "1.2.0")

        // A record pointing anywhere but our staging name never deletes that path.
        let precious = apps.appendingPathComponent("Precious.app")
        try makeBundle(at: precious, version: "1.0.0")
        try SelfUpdateInstaller.writePending(PendingSelfUpdate(version: "1.2.0", appPath: app.path, stagingPath: precious.path))
        _ = SelfUpdateInstaller.recoverOrFinalize(currentVersion: "1.2.0", bundleURL: app)
        XCTAssertTrue(FileManager.default.fileExists(atPath: precious.path))
    }

    // MARK: - Install flow (real hdiutil, faked network and relaunch)

    private final class FakeDownloader: SelfUpdateDownloading, @unchecked Sendable {
        let releases: [GitHubRelease]
        let files: [String: URL]
        init(releases: [GitHubRelease], files: [String: URL]) { self.releases = releases; self.files = files }
        func fetchReleases() async throws -> [GitHubRelease] { releases }
        func download(_ url: URL, to destination: URL, maxBytes: Int64) async throws {
            guard let source = files[url.lastPathComponent] else { throw SelfUpdateError.download }
            try? FileManager.default.removeItem(at: destination)
            try FileManager.default.copyItem(at: source, to: destination)
        }
    }

    /// Build a signed DMG holding a fake TokdashCompanion.app of `version`.
    private func makeSignedRelease(version: String, key: P256.Signing.PrivateKey, signatureKey: P256.Signing.PrivateKey? = nil) throws -> FakeDownloader {
        let srcFolder = temp.appendingPathComponent("dmg-src-\(UUID().uuidString)", isDirectory: true)
        try makeBundle(at: srcFolder.appendingPathComponent("TokdashCompanion.app"), version: version)
        let name = "Tokdash-Companion-\(version)-macos-universal-unsigned.dmg"
        let dmg = temp.appendingPathComponent(name)
        let create = Process()
        create.executableURL = URL(fileURLWithPath: "/usr/bin/hdiutil")
        create.arguments = ["create", "-quiet", "-volname", "Tokdash Companion", "-srcfolder", srcFolder.path, "-format", "UDZO", "-ov", dmg.path]
        try create.run()
        create.waitUntilExit()
        XCTAssertEqual(create.terminationStatus, 0, "hdiutil create")
        let data = try Data(contentsOf: dmg)
        let sig = temp.appendingPathComponent(name + ".sig")
        try (signatureKey ?? key).signature(for: data).derRepresentation.write(to: sig)
        let release = GitHubRelease(tagName: "companion-v\(version)", assets: [
            GitHubReleaseAsset(name: name, size: Int64(data.count)),
            GitHubReleaseAsset(name: name + ".sig", size: 71),
        ])
        return FakeDownloader(releases: [release], files: [name: dmg, name + ".sig": sig])
    }

    @MainActor
    func testInstallSwapsInTheVerifiedBundleAndKeepsTheOldOneUntilFinalized() async throws {
        let key = P256.Signing.PrivateKey()
        let app = temp.appendingPathComponent("Applications/TokdashCompanion.app")
        try makeBundle(at: app, version: "1.1.0")
        let installer = SelfUpdateInstaller(downloader: try makeSignedRelease(version: "1.2.0", key: key))
        installer.trustedKeys = [key.publicKey.derRepresentation.base64EncodedString()]
        var launched: URL?
        installer.handOffOverride = { url in launched = url; return true }
        var phases: [SelfUpdateState] = []
        try await installer.install(version: "1.2.0", bundleURL: app) { phases.append($0) }

        XCTAssertEqual(launched, app)
        XCTAssertEqual(bundleVersion(app), "1.2.0", "the new bundle sits at the original path")
        let staging = SelfUpdatePlan.stagingURL(for: app, version: "1.2.0")
        XCTAssertEqual(bundleVersion(staging), "1.1.0", "the old bundle is kept until the new one finalizes")
        XCTAssertEqual(SelfUpdateInstaller.readPending()?.version, "1.2.0")
        XCTAssertEqual(phases, [.preparing, .downloading, .verifying, .installing, .restarting])

        XCTAssertEqual(SelfUpdateInstaller.recoverOrFinalize(currentVersion: "1.2.0", bundleURL: app), .finalized)
        XCTAssertFalse(FileManager.default.fileExists(atPath: staging.path))
    }

    @MainActor
    func testFailedRelaunchPutsTheOldBundleBack() async throws {
        let key = P256.Signing.PrivateKey()
        let app = temp.appendingPathComponent("Applications/TokdashCompanion.app")
        try makeBundle(at: app, version: "1.1.0")
        let installer = SelfUpdateInstaller(downloader: try makeSignedRelease(version: "1.2.0", key: key))
        installer.trustedKeys = [key.publicKey.derRepresentation.base64EncodedString()]
        installer.handOffOverride = { _ in false }
        do {
            try await installer.install(version: "1.2.0", bundleURL: app) { _ in }
            XCTFail("expected a relaunch failure")
        } catch let error as SelfUpdateError {
            XCTAssertEqual(error, .relaunch)
        }
        XCTAssertEqual(bundleVersion(app), "1.1.0", "the running version is back in place")
        XCTAssertFalse(FileManager.default.fileExists(atPath: SelfUpdatePlan.stagingURL(for: app, version: "1.2.0").path))
        XCTAssertNil(SelfUpdateInstaller.readPending())
    }

    @MainActor
    func testBadSignatureNeverTouchesTheInstalledApp() async throws {
        let key = P256.Signing.PrivateKey()
        let app = temp.appendingPathComponent("Applications/TokdashCompanion.app")
        try makeBundle(at: app, version: "1.1.0")
        // Signed by a key the app does not trust.
        let installer = SelfUpdateInstaller(downloader: try makeSignedRelease(version: "1.2.0", key: key, signatureKey: P256.Signing.PrivateKey()))
        installer.trustedKeys = [key.publicKey.derRepresentation.base64EncodedString()]
        installer.handOffOverride = { _ in XCTFail("must not relaunch"); return true }
        do {
            try await installer.install(version: "1.2.0", bundleURL: app) { _ in }
            XCTFail("expected a signature failure")
        } catch let error as SelfUpdateError {
            XCTAssertEqual(error, .signature)
        }
        XCTAssertEqual(bundleVersion(app), "1.1.0")
        XCTAssertFalse(FileManager.default.fileExists(atPath: SelfUpdatePlan.stagingURL(for: app, version: "1.2.0").path))
        XCTAssertNil(SelfUpdateInstaller.readPending())
    }

    @MainActor
    func testReleaseWithoutSignatureIsNotInstallable() async throws {
        let app = temp.appendingPathComponent("Applications/TokdashCompanion.app")
        try makeBundle(at: app, version: "1.1.0")
        let release = GitHubRelease(tagName: "companion-v1.2.0", assets: [
            GitHubReleaseAsset(name: "Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg", size: 1000),
        ])
        let installer = SelfUpdateInstaller(downloader: FakeDownloader(releases: [release], files: [:]))
        installer.trustedKeys = [P256.Signing.PrivateKey().publicKey.derRepresentation.base64EncodedString()]
        do {
            try await installer.install(version: "1.2.0", bundleURL: app) { _ in }
            XCTFail("expected releaseUnsigned")
        } catch let error as SelfUpdateError {
            XCTAssertEqual(error, .releaseUnsigned)
        }
        XCTAssertEqual(bundleVersion(app), "1.1.0")
    }

    @MainActor
    func testControllerOffersInstallOnlyWhenEligible() {
        let controller = SelfUpdateController()
        controller.setBlockForTesting(.eligible)
        XCTAssertTrue(controller.canInstall(version: "9.9.9"))
        XCTAssertFalse(controller.canInstall(version: nil))
        controller.setBlockForTesting(.notProvisioned)
        XCTAssertFalse(controller.canInstall(version: "9.9.9"))
        XCTAssertNil(controller.blockText, "an unprovisioned build keeps the browser link without a caption")
        controller.setBlockForTesting(.readOnlyLocation)
        XCTAssertNotNil(controller.blockText)
    }

    func testFailureTextNamesTheReasonAndThatNothingChanged() {
        L10n.current = .english
        let text = SelfUpdateState.failed(.signature).statusText ?? ""
        XCTAssertTrue(text.contains(L10n.t("self_update_err_signature")))
        XCTAssertTrue(text.contains("still in place"))
        XCTAssertNil(SelfUpdateState.idle.statusText)
    }

    func testSelfUpdateStringsExistInBothLanguages() {
        let en = Set(L10n.keys(for: .english)), zh = Set(L10n.keys(for: .zhHans))
        for key in en where key.hasPrefix("self_update_") {
            XCTAssertTrue(zh.contains(key), "missing zh-Hans for \(key)")
        }
    }

    func testUpdateChecksAreOptInAndIgnoreTheOldDefaultOnKey() throws {
        // 1.1.0 wrote automaticUpdateChecks: true for everyone; that is not consent.
        let legacy = Data("""
        {"baseURL": "http://127.0.0.1:55423", "automaticUpdateChecks": true}
        """.utf8)
        XCTAssertFalse(try JSONDecoder().decode(CompanionSettings.self, from: legacy).automaticUpdateChecks)
        XCTAssertFalse(CompanionSettings().automaticUpdateChecks)
        var opted = CompanionSettings()
        opted.automaticUpdateChecks = true
        let again = try JSONDecoder().decode(CompanionSettings.self, from: JSONEncoder().encode(opted))
        XCTAssertTrue(again.automaticUpdateChecks, "an explicit opt-in round-trips under the new key")
    }
}
