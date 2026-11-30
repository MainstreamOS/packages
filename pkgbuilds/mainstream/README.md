# mainstream

The default Mainstream OS kernel: Arch Linux's kernel and configuration, built with GCC for any x86-64 CPU, plus hardware fixes Arch's kernel does not carry yet. That includes support for Intel Macs with the T2 chip, and fixes for AMD displays, zram, input devices, Wi-Fi and more. It is built and boot-tested in this repository's CI and published in `[mainstream]`.

Source: the `mainstream-default-<version>` tags of [MainstreamOS/linux](https://github.com/MainstreamOS/linux).

## Credits

Mainstream's kernels incorporate patches, drivers, and packaging work from:

- **[CachyOS](https://github.com/CachyOS/linux-cachyos)**: selected hardware fixes and upstream backports.
- **[t2linux](https://github.com/t2linux/linux-t2-patches)**: patches for Intel Macs with the Apple T2 chip.
- **[Omarchy](https://github.com/omacom/omarchy-pkgs)**: additional hardware fixes.
- **[Asahi Linux](https://github.com/AsahiLinux/linux)**: Apple hardware drivers.
- **[Arch Linux](https://gitlab.archlinux.org/archlinux/packaging/packages/linux)**: the base kernel, its configuration and its packaging.
