import type { Metadata } from "next";
/* eslint-disable @next/next/no-html-link-for-pages -- Full reload clears AdSense on excluded routes. */
import { notFound } from "next/navigation";
import { ArticleByline, ArticleTrustPanel } from "../../ArticleTrustPanel";
import { EditorialHeader } from "../../EditorialHeader";
import { RelatedArticleList } from "../../RelatedArticleList";
import { caseStudyPath } from "../../case-studies/caseStudyData";
import { buildToolUrl } from "../../deploymentConfig";
import { buildArticleJsonLd, formatEditorialDate, serializeJsonLd } from "../../editorialData";
import { getRelatedArticles } from "../../relatedArticles";
import { guideArticles, guidePath } from "../guideData";
import type { GuideArticle } from "../guideData";
import { siteConfig } from "../../siteConfig";
import { PublisherAdSense } from "../../PublisherAdSense";

type GuidePageProps = {
  params: Promise<{
    slug: string;
  }>;
};

export const dynamicParams = false;

function getGuide(slug: string): GuideArticle | undefined {
  return guideArticles.find((article) => article.slug === slug);
}

export function generateStaticParams() {
  return guideArticles.map((article) => ({
    slug: article.slug,
  }));
}

export async function generateMetadata({ params }: GuidePageProps): Promise<Metadata> {
  const { slug } = await params;
  const article = getGuide(slug);
  if (!article) {
    return { title: "SEC Filing Guide" };
  }

  return {
    title: article.title,
    description: article.description,
    alternates: { canonical: guidePath(article.slug) },
    openGraph: {
      title: article.title,
      description: article.description,
      url: `${siteConfig.url}${guidePath(article.slug)}`,
      type: "article",
    },
  };
}

export default async function GuidePage({ params }: GuidePageProps) {
  const { slug } = await params;
  const article = getGuide(slug);
  if (!article) notFound();
  const jsonLd = buildArticleJsonLd({ ...article, path: guidePath(article.slug) });
  const relatedArticles = getRelatedArticles("guide", article.slug);
  const toolUrl = buildToolUrl();

  return (
    <main className="min-h-screen bg-slate-50">
      <script type="application/ld+json" dangerouslySetInnerHTML={{ __html: serializeJsonLd(jsonLd) }} />
      <PublisherAdSense />
      <div className="mx-auto max-w-7xl px-4 pt-2 sm:px-6">
        <EditorialHeader current="guides" />
      </div>
      <article className="mx-auto max-w-3xl px-4 py-10 sm:px-6">
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <a href="/guides" className="font-medium text-blue-700 hover:underline">
            Guides
          </a>
          <span className="text-slate-300">/</span>
          <span className="text-slate-500">{article.readingTime}</span>
        </div>

        <header className="mt-6 border-b border-slate-200 pb-6">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">
            <time dateTime={article.updatedAt}>Updated {formatEditorialDate(article.updatedAt)}</time>
          </p>
          <h1 className="mt-2 text-3xl font-semibold tracking-tight text-slate-950">
            {article.title}
          </h1>
          <p className="mt-4 text-base leading-7 text-slate-600">{article.description}</p>
          <ArticleByline article={article} />
        </header>

        <div className="mt-8 space-y-8">
          {article.sections.map((section) => (
            <section key={section.title}>
              <h2 className="text-xl font-semibold text-slate-950">{section.title}</h2>
              <div className="mt-3 space-y-4 text-sm leading-7 text-slate-700">
                {section.body.map((paragraph) => (
                  <p key={paragraph}>{paragraph}</p>
                ))}
                {section.caseStudy?.sources?.length ? (
                  <div className="border-l-2 border-slate-300 pl-4">
                    <h3 className="font-semibold text-slate-900">SEC 원문에서 확인하기</h3>
                    <ul className="mt-2 list-disc space-y-2 pl-5">
                      {section.caseStudy.sources.map((source) => (
                        <li key={source.url}>
                          <a className="text-blue-700 underline underline-offset-4" href={source.url}>
                            {source.label}
                          </a>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {section.caseStudy && (
                  <p>
                    <a className="font-medium text-blue-700 underline" href={caseStudyPath(section.caseStudy.slug)}>
                      {section.caseStudy.label}
                    </a>
                  </p>
                )}
              </div>
            </section>
          ))}
        </div>

        <ArticleTrustPanel article={article} />
        <RelatedArticleList articles={relatedArticles} />

        <footer className="mt-10 rounded-lg border border-slate-200 bg-white p-5 text-sm leading-6 text-slate-600">
          <p>
            이 글은 투자 조언이 아니라 SEC 공시를 직접 검토하기 위한 교육용 자료입니다. 중요한
            숫자는 원문 SEC 보고서, 회사 IR 자료, 회계 주석과 함께 확인해야 합니다.
          </p>
          <a href={toolUrl} className="mt-3 inline-block font-medium text-blue-700 hover:underline">
            분석 도구로 이동
          </a>
        </footer>
      </article>
    </main>
  );
}
