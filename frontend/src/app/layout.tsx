import "./globals.css";
import { connection } from "next/server";
import { Providers } from "@/components/providers";

export default async function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  // The Content-Security-Policy carries a per-request nonce (src/proxy.ts), and
  // Next can only stamp a nonce onto pages rendered per request. Waiting for
  // the request here makes every page dynamic.
  await connection();

  return (
    <html lang="en" className="dark" suppressHydrationWarning>
      <head>
        <title>Synthiq Voice</title>
        <meta name="description" content="AI-powered voice agent platform" />
        <link rel="icon" href="/favicon.svg" type="image/svg+xml" />
      </head>
      <body className="antialiased">
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
