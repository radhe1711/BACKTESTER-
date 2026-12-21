// The icon Explorer and the taskbar show for the .exe.
fn main() {
    #[cfg(windows)]
    winresource::WindowsResource::new().set_icon("marketreplay.ico").compile().expect("the icon goes in the exe");
}
