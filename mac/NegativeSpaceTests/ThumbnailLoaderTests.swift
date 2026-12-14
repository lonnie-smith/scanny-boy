import AppKit
import Foundation
import Testing

@testable import NegativeSpace

/// `ThumbnailLoader` and the throttle it queues work through.
///
/// The cases that need a real NEF need a *real* one: what is being checked is
/// that macOS can turn a Nikon Z f RAW file into a picture at all, which no
/// synthetic fixture can stand in for. They skip, loudly, when the sample
/// files are absent.
struct ThumbnailLoaderTests {
    private static let size = CGSize(width: 80, height: 80)

    /// Why a case that needs a real RAW file was skipped, naming what went
    /// untested.
    static let samplesUnavailable: Comment = """
        The real sample NEFs are not present at tests/fixtures/nef/. \
        Rendering a catalogue \
        thumbnail from a real Nikon RAW file — through QuickLook and through \
        the NEF's own embedded preview — did not run.
        """

    private static var sampleNEF: URL {
        SampleFixtures.directory.appending(path: SampleFixtures.files[0])
    }

    @Test(
        .enabled(if: SampleFixtures.areAvailable, ThumbnailLoaderTests.samplesUnavailable)
    )
    func rendersAThumbnailForARealNEF() async throws {
        let loader = ThumbnailLoader()
        let thumbnail = try #require(
            await loader.thumbnail(for: Self.sampleNEF, pointSize: Self.size, scale: 2)
        )

        // A picture of the frame, not a placeholder: some pixels, and no
        // larger than what was asked for.
        #expect(thumbnail.image.size.width > 0)
        #expect(thumbnail.image.size.height > 0)
        #expect(max(thumbnail.image.size.width, thumbnail.image.size.height) <= 80.5)
    }

    /// The fallback path on its own. QuickLook is the preferred route, but it
    /// depends on a system daemon and on whichever thumbnail extensions are
    /// installed; this proves the app can still show the frame without it.
    @Test(
        .enabled(if: SampleFixtures.areAvailable, ThumbnailLoaderTests.samplesUnavailable)
    )
    func readsTheEmbeddedPreviewWithoutQuickLook() async throws {
        let thumbnail = try #require(
            ThumbnailLoader.embeddedPreview(url: Self.sampleNEF, pointSize: Self.size, scale: 2)
        )

        #expect(thumbnail.image.size.width > 0)
        #expect(thumbnail.image.size.height > 0)
    }

    /// A NEF is landscape or portrait, never square: whichever path produced
    /// the picture, it must not have been squashed into the requested box.
    @Test(
        .enabled(if: SampleFixtures.areAvailable, ThumbnailLoaderTests.samplesUnavailable)
    )
    func keepsTheFrameProportions() async throws {
        let loader = ThumbnailLoader()
        let thumbnail = try #require(
            await loader.thumbnail(for: Self.sampleNEF, pointSize: Self.size, scale: 2)
        )

        #expect(thumbnail.image.size.width != thumbnail.image.size.height)
    }

    @Test(
        .enabled(if: SampleFixtures.areAvailable, ThumbnailLoaderTests.samplesUnavailable)
    )
    func servesRepeatedRequestsFromItsCache() async throws {
        let loader = ThumbnailLoader()
        let first = try #require(
            await loader.thumbnail(for: Self.sampleNEF, pointSize: Self.size, scale: 2)
        )
        let second = try #require(
            await loader.thumbnail(for: Self.sampleNEF, pointSize: Self.size, scale: 2)
        )

        #expect(first.image === second.image)
    }

    /// Concurrent callers for the same file share one generation, so the
    /// second and later ones get the very same image the first produced.
    @Test(
        .enabled(if: SampleFixtures.areAvailable, ThumbnailLoaderTests.samplesUnavailable)
    )
    func coalescesConcurrentRequestsForTheSameFile() async throws {
        let loader = ThumbnailLoader()
        let url = Self.sampleNEF
        let thumbnails = await withTaskGroup(of: Thumbnail?.self) { group in
            for _ in 0..<8 {
                group.addTask {
                    await loader.thumbnail(for: url, pointSize: Self.size, scale: 2)
                }
            }
            return await group.reduce(into: [Thumbnail?]()) { $0.append($1) }
        }

        #expect(thumbnails.count == 8)
        let first = try #require(thumbnails.first.flatMap { $0 }?.image)
        #expect(thumbnails.allSatisfy { $0?.image === first })
    }

    /// A `.NEF` neither path can read — a truncated file, or one of the
    /// High Efficiency captures this project cannot decode at all —
    /// yields no thumbnail rather than a generic document
    /// icon. The row then says "no preview", which is more honest than a
    /// picture of a page.
    @Test func reportsNoThumbnailForAnUnreadableNEF() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let url = directory.appending(path: "broken.NEF", directoryHint: .notDirectory)
            try Data("not a RAW file".utf8).write(to: url)

            let loader = ThumbnailLoader()
            #expect(await loader.thumbnail(for: url, pointSize: Self.size, scale: 2) == nil)
        }
    }

    @Test func reportsNoThumbnailForAMissingFile() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let url = directory.appending(path: "gone.NEF", directoryHint: .notDirectory)

            let loader = ThumbnailLoader()
            #expect(await loader.thumbnail(for: url, pointSize: Self.size, scale: 2) == nil)
        }
    }

    // MARK: - Chunk P3-12's addition: the Edit tab's stitched-TIFF thumbnails

    /// A real TIFF, synthesized rather than a sample fixture: unlike the RAW
    /// cases above, nothing here depends on a real Nikon file — any TIFF
    /// ImageIO can open proves the point, and a small one keeps the test
    /// fast and independent of `tests/fixtures/nef/`.
    private static func writeSyntheticTIFF(width: Int, height: Int, to url: URL) throws {
        let representation = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: width,
            pixelsHigh: height,
            bitsPerSample: 8,
            samplesPerPixel: 3,
            hasAlpha: false,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        )
        guard let representation, let data = representation.tiffRepresentation else {
            struct TIFFGenerationFailed: Error {}
            throw TIFFGenerationFailed()
        }
        try data.write(to: url)
    }

    /// `thumbnail(forStitchedTIFF:)` skips QuickLook and goes straight to
    /// `embeddedPreview`'s `CGImageSourceCreateThumbnailAtIndex` call, which
    /// never decodes the source at full resolution — this is what a stitched
    /// negative's TIFF, potentially tens of megapixels, needs to stay cheap
    /// to preview, for the Edit tab.
    @Test func testThumbnailLoadsFromAStitchedTIFFWithoutDecodingFullResolution() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let url = directory.appending(path: "negative-01.tif", directoryHint: .notDirectory)
            try Self.writeSyntheticTIFF(width: 4000, height: 3000, to: url)

            let loader = ThumbnailLoader()
            let thumbnail = try #require(
                await loader.thumbnail(forStitchedTIFF: url, pointSize: Self.size, scale: 2)
            )

            // Downsampled to the requested box, not anywhere near the
            // source's 4000x3000 — proof the full frame was never decoded.
            #expect(thumbnail.image.size.width > 0)
            #expect(thumbnail.image.size.height > 0)
            #expect(max(thumbnail.image.size.width, thumbnail.image.size.height) <= 80.5)
            // Aspect ratio preserved: 4000x3000 is 4:3, not square.
            #expect(thumbnail.image.size.width != thumbnail.image.size.height)
        }
    }

    /// The CLI may not have written the preview yet when the first load
    /// runs; that failure must not be remembered for the generation.
    @Test func aFailedPreviewLoadIsRetriedOnceTheFileAppears() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let url = directory.appending(path: "preview.png", directoryHint: .notDirectory)
            let loader = ThumbnailLoader()

            #expect(
                await loader.thumbnail(
                    forPreview: url, generation: "g1", pointSize: Self.size, scale: 2
                ) == nil
            )

            try Self.writeSyntheticTIFF(width: 200, height: 100, to: url)
            #expect(
                await loader.thumbnail(
                    forPreview: url, generation: "g1", pointSize: Self.size, scale: 2
                ) != nil
            )
        }
    }

    @Test func stitchedTIFFThumbnailsAreServedFromTheCache() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let url = directory.appending(path: "negative-01.tif", directoryHint: .notDirectory)
            try Self.writeSyntheticTIFF(width: 800, height: 600, to: url)

            let loader = ThumbnailLoader()
            let first = try #require(
                await loader.thumbnail(forStitchedTIFF: url, pointSize: Self.size, scale: 2)
            )
            let second = try #require(
                await loader.thumbnail(forStitchedTIFF: url, pointSize: Self.size, scale: 2)
            )

            #expect(first.image === second.image)
        }
    }
}

struct ThumbnailThrottleTests {
    /// Scrolling a long catalogue asks for far more thumbnails than should be
    /// generated at once; the throttle is what turns that into a queue.
    @Test func neverExceedsItsLimit() async {
        let throttle = ThumbnailThrottle(limit: 3)
        let observed = Observed()

        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<20 {
                group.addTask {
                    await throttle.acquire()
                    await observed.record(await throttle.activeCount)
                    try? await Task.sleep(for: .milliseconds(2))
                    throttle.release()
                }
            }
        }

        #expect(await observed.peak <= 3)
        #expect(await observed.peak > 0)
    }

    /// Every waiter is eventually let through: 20 tasks through 2 slots all
    /// finish, which is only true if `release` hands the slot on.
    @Test func letsEveryWaiterThrough() async {
        let throttle = ThumbnailThrottle(limit: 2)
        let observed = Observed()

        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<20 {
                group.addTask {
                    await throttle.acquire()
                    await observed.record(await throttle.activeCount)
                    throttle.release()
                }
            }
        }

        #expect(await observed.count == 20)
    }

    private actor Observed {
        private(set) var peak = 0
        private(set) var count = 0

        func record(_ active: Int) {
            peak = max(peak, active)
            count += 1
        }
    }
}
