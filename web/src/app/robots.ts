import type { MetadataRoute } from 'next';

/**
 * `/robots.txt`: crawlers stay out (2026-12-09).
 *
 * Tripsmith is a portfolio project: people reach it from the portfolio link, not from search.
 * Before this, search, AI and SEO crawlers were almost all of its traffic (6 human package views
 * in 22 days against ~3,700 api requests), and each visit to an expired page woke the Python api
 * from cold. Those cold starts used most of the Vercel Hobby account's 4 h Fluid Active CPU, and
 * the account was paused for 30 days. So every crawler is asked to stay out, there is no sitemap,
 * and the root layout plus `next.config.ts` send `noindex`.
 *
 * Link-preview bots are the exception. They fetch one page when someone shares the link, so the
 * card still shows on LinkedIn, WhatsApp, Slack and the rest. They read the cached page, not the
 * api.
 *
 * This is a request, not a lock: a bot that ignores it is the Vercel Firewall's job.
 */
const LINK_PREVIEW_BOTS = [
  'facebookexternalhit',
  'LinkedInBot',
  'Twitterbot',
  'Slackbot-LinkExpanding',
  'WhatsApp',
  'TelegramBot',
  'Discordbot',
];

export default function robots(): MetadataRoute.Robots {
  return {
    rules: [
      { userAgent: LINK_PREVIEW_BOTS, allow: '/' },
      { userAgent: '*', disallow: '/' },
    ],
  };
}
