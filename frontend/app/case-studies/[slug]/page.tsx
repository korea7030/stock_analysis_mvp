import type { Metadata } from "next";
/* eslint-disable @next/next/no-html-link-for-pages -- Full reload clears AdSense on excluded routes. */
import { notFound } from "next/navigation";
import Script from "next/script";
import { ArticleByline, ArticleTrustPanel } from "../../ArticleTrustPanel";
import { EditorialHeader } from "../../EditorialHeader";
import { buildToolUrl } from "../../deploymentConfig";
import { RelatedArticleList } from "../../RelatedArticleList";
import { buildArticleJsonLd, formatEditorialDate, serializeJsonLd } from "../../editorialData";
import { getRelatedArticles } from "../../relatedArticles";
import { caseStudies, caseStudyPath } from "../caseStudyData";
import { siteConfig } from "../../siteConfig";
import { PublisherAdSense } from "../../PublisherAdSense";

type CaseStudyPageProps = {
  params: Promise<{
    slug: string;
  }>;
};

export const dynamicParams = false;

const quarterlyFilers = new Map([
  ["googl-2026-q2-8k-cash-flow-comparison", { ticker: "GOOGL", name: "Alphabet" }],
  ["pltr-2026-q2-filing-date-vs-report-period", { ticker: "PLTR", name: "Palantir" }],
  ["aapl-2026-q3-balance-sheet-date-order", { ticker: "AAPL", name: "Apple" }],
  ["amd-2026-q2-income-statement-periods", { ticker: "AMD", name: "AMD" }],
  ["ionq-8k-10q-warrant-liability", { ticker: "IONQ", name: "IonQ" }],
]);

function getCaseStudy(slug: string) {
  return caseStudies.find((study) => study.slug === slug);
}

export function generateStaticParams() {
  return caseStudies.map((study) => ({
    slug: study.slug,
  }));
}

export async function generateMetadata({ params }: CaseStudyPageProps): Promise<Metadata> {
  const { slug } = await params;
  const study = getCaseStudy(slug);
  if (!study) return { title: "SEC Filing Case Study" };

  return {
    title: study.title,
    description: study.description,
    alternates: { canonical: caseStudyPath(study.slug) },
    openGraph: {
      title: study.title,
      description: study.description,
      url: `${siteConfig.url}${caseStudyPath(study.slug)}`,
      type: "article",
    },
  };
}

export default async function CaseStudyPage({ params }: CaseStudyPageProps) {
  const { slug } = await params;
  const study = getCaseStudy(slug);
  if (!study) notFound();
  const jsonLd = buildArticleJsonLd({ ...study, path: caseStudyPath(study.slug) });
  const relatedArticles = getRelatedArticles("case-study", study.slug);
  const filer = quarterlyFilers.get(study.slug);
  const isAlphabet = filer?.ticker === "GOOGL";

  return (
    <main className="min-h-screen bg-slate-50">
      <script type="application/ld+json" dangerouslySetInnerHTML={{ __html: serializeJsonLd(jsonLd) }} />
      <PublisherAdSense />
      <div className="mx-auto max-w-7xl px-4 pt-2 sm:px-6">
        <EditorialHeader current="case-studies" />
      </div>
      <article className="mx-auto max-w-3xl px-4 py-10 sm:px-6">
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <a href="/case-studies" className="font-medium text-blue-700 hover:underline">
            Case studies
          </a>
          <span className="text-slate-300">/</span>
          <time dateTime={study.updatedAt} className="text-slate-500">
            Updated {formatEditorialDate(study.updatedAt)}
          </time>
        </div>

        <header className="mt-6 border-b border-slate-200 pb-6">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">
            Source-based review
          </p>
          <h1 className="mt-2 text-3xl font-semibold tracking-tight text-slate-950">
            {study.title}
          </h1>
          <p className="mt-4 text-base leading-7 text-slate-600">{study.description}</p>
          <ArticleByline article={study} />
          {isAlphabet && (
            <div className="mt-4 flex flex-wrap gap-4 text-sm font-medium text-blue-700">
              {study.sources.filter((source) => source.documentType.includes("Exhibit 99.1")).map((source) => (
                <a key={source.url} className="underline underline-offset-4" href={buildToolUrl({
                  ticker: "GOOGL", form: "8-K", accession_number: source.accessionNumber,
                  document: new URL(source.url).pathname.split("/").pop(),
                })}>
                  {source.publishedAt?.startsWith("2026-07") ? "2분기" : "3분기"} 실적표 열기
                </a>
              ))}
            </div>
          )}
        </header>

        <div className="mt-8 space-y-8">
          {study.sections.map((section) => (
            <section key={section.title}>
              <h2 className="text-xl font-semibold text-slate-950">{section.title}</h2>
              <div className="mt-3 space-y-4 text-sm leading-7 text-slate-700">
                {section.body.map((paragraph) => (
                  <p key={paragraph}>{paragraph}</p>
                ))}
              </div>
            </section>
          ))}
        </div>

        <ArticleTrustPanel article={study} />
        {isAlphabet && <Script src="/alphabet-filing-clicks.js" strategy="afterInteractive" />}
        {filer && (
          <aside className="mt-6 border-l-2 border-slate-300 pl-4 text-sm leading-6 text-slate-700">
            <a
              className="font-medium text-blue-700 underline underline-offset-4"
              href={buildToolUrl({ ticker: filer.ticker, form: "10-Q" })}
              data-filing-link={isAlphabet ? "latest_10q" : undefined}
            >
              {filer.name} 최신 10-Q 조회
            </a>
            <p className="mt-2">
              {isAlphabet
                ? "최신 10-Q는 이 글의 분석 기간과 다를 수 있습니다. 분기별 현금흐름은 글 상단의 2분기·3분기 실적표에서 확인하세요."
                : "최신 10-Q는 이 글에서 분석한 기간과 다를 수 있습니다. 당시 수치는 위 1차 출처의 공시 원문에서 확인하세요."}
            </p>
          </aside>
        )}
        <RelatedArticleList articles={relatedArticles} />

        <footer className="mt-10 rounded-lg border border-slate-200 bg-white p-5 text-sm leading-6 text-slate-600">
          <p>
            이 사례는 투자 조언이 아니라 자동 추출 결과를 원문과 대조하는 방법을 설명하기 위한
            교육용 자료입니다.
          </p>
          <a href="/methodology" className="mt-3 inline-block font-medium text-blue-700 hover:underline">
            분석 방법론 보기
          </a>
        </footer>
      </article>
    </main>
  );
}
