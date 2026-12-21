cask "synth-code" do
  arch arm: "arm64"

  version "{{VERSION}}"
  sha256 "{{DMG_SHA256}}"

  url "{{DMG_URL}}"
  name "Synth Code"
  desc "Native macOS companion and desktop workspace for Synth Code"
  homepage "https://www.usesynth.ai/synth-code"

  livecheck do
    url "{{APPCAST_URL}}"
    strategy :sparkle, &:short_version
  end

  auto_updates true
  conflicts_with formula: "synth-code"
  depends_on arch: :arm64
  depends_on macos: ">= :sequoia"

  app "Synth Code.app"
  binary "#{appdir}/Synth Code.app/Contents/Resources/cli/synth-code", target: "synth-code"

  zap trash: [
    "~/Library/Application Support/Synth Code",
    "~/Library/Preferences/ai.usesynth.code.SideAngel.plist",
    "~/Library/Caches/ai.usesynth.code.SideAngel",
  ]
end
