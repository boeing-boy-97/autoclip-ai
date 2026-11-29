import type { Metadata, Viewport } from "next";

import "./globals.css";
import { SessionProvider } from "@/lib/session";
import { Shell } from "@/components/Shell";

export const metadata: Metadata = {
  title: "AutoClipper AI",
  description: "Turn long recordings into vertical clips, with captions that match the audio.",
  applicationName: "AutoClipper AI",
};

export const viewport: Viewport = {
  // The app is a dark UI; saying so stops the white flash before the stylesheet applies.
  themeColor: "#0b0d12",
  // Without this a phone renders the page at 980px and shrinks it, which makes the sign-in card
  // unreadable. It is the one line that decides whether the layout is usable on mobile at all.
  width: "device-width",
  initialScale: 1,
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <SessionProvider>
          <Shell>{children}</Shell>
        </SessionProvider>
      </body>
    </html>
  );
}
