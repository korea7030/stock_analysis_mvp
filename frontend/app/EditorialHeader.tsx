/* eslint-disable @next/next/no-html-link-for-pages -- Full reload clears AdSense on excluded routes. */
import { buildToolUrl } from "./deploymentConfig";
import { siteConfig } from "./siteConfig";

type EditorialSection = "home" | "case-studies" | "guides" | "methodology";

type EditorialHeaderProps = {
  current?: EditorialSection;
};

const navigation = [
  { key: "case-studies", href: "/case-studies", label: "공시 분석" },
  { key: "guides", href: "/guides", label: "가이드" },
  { key: "methodology", href: "/methodology", label: "방법론" },
] as const;

export function EditorialHeader({ current }: EditorialHeaderProps) {
  const toolUrl = buildToolUrl();

  return (
    <header className="border-b border-slate-200 pb-5 pt-2">
      <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
        <a
          href="/"
          aria-current={current === "home" ? "page" : undefined}
          className="text-lg font-semibold tracking-tight text-slate-950"
        >
          {siteConfig.name}
        </a>
        <nav aria-label="주요 메뉴" className="flex flex-wrap gap-x-5 gap-y-2 text-sm text-slate-600">
          {navigation.map((item) => (
            <a
              key={item.key}
              href={item.href}
              aria-current={current === item.key ? "page" : undefined}
              className={
                current === item.key
                  ? "font-medium text-blue-700"
                  : "hover:text-slate-950 hover:underline"
              }
            >
              {item.label}
            </a>
          ))}
          <a href={toolUrl} className="font-medium text-blue-700 hover:underline">
            분석 도구
          </a>
        </nav>
      </div>
    </header>
  );
}
