class Wtdeck < Formula
  desc "Terminal dashboard for Git worktrees and guarded cleanup"
  homepage "https://github.com/KalleChen/wtdeck"
  license "MIT"
  head "https://github.com/KalleChen/wtdeck.git", branch: "main"

  depends_on "fzf"
  depends_on "git"
  depends_on "python@3.14"

  def install
    libexec.install Dir["wtdeck*.py"]
    libexec.install "wtdeck.zsh", "wtdeck.bash", "wtdeck.fish"
    (bin/"wtdeck").write <<~SH
      #!/bin/sh
      exec "#{Formula["python@3.14"].opt_bin}/python3.14" "#{libexec}/wtdeck.py" "$@"
    SH
  end

  def caveats
    <<~EOS
      For Enter to change directories, source the matching shell integration.
        source #{opt_libexec}/wtdeck.zsh
        source #{opt_libexec}/wtdeck.bash
        source #{opt_libexec}/wtdeck.fish
    EOS
  end

  test do
    assert_match "Worktree dashboard", shell_output("#{bin}/wtdeck --help")
    assert_equal "[]", shell_output("#{bin}/wtdeck history --json").strip
  end
end
