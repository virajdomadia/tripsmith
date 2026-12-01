import type { Metadata } from 'next';
import Link from 'next/link';
import { Container } from '@/components/site/Container';
import { PageHead } from '@/components/site/PageHead';
import { MCP_CLIENTS, MCP_LIMIT, MCP_PROMPT, MCP_TOOLS, MCP_URL } from '@/lib/mcp';
import { absolute } from '@/lib/seo/site-url';

// Static: nothing here comes from the api, so the page is built once and served from the CDN.
export const dynamic = 'force-static';

export const metadata: Metadata = {
  title: 'Use Tripsmith from your AI assistant',
  description:
    'Tripsmith runs a remote MCP server: Claude, ChatGPT, Cursor or any MCP client can search our packages, check dates and seats, and hand you a link to book here.',
  alternates: { canonical: absolute('/developers') },
};

const code = 'rounded-md bg-bg2 px-1.5 py-0.5 font-mono text-[14px] text-ink';

export default function DevelopersPage() {
  return (
    <Container className="pb-20">
      <PageHead
        crumb="Developers"
        title="Plan a Tripsmith trip from your AI assistant"
        lede="Our MCP server lets Claude, ChatGPT, Cursor or any MCP client search our packages, check real dates and seats, hand you a link to book on this site, and send us an enquiry once you approve it."
      />

      <section className="mt-8 max-w-[70ch]" aria-labelledby="url">
        <h2 id="url" className="text-xl">
          The server
        </h2>
        <p className="mt-2 text-ink2">
          Remote MCP over Streamable HTTP. The public server needs no sign-in and no API key.
        </p>
        <p className="mt-2 text-ink2">
          Tripsmith is a portfolio demo, not a real travel agency: an enquiry you send reaches a
          demo inbox, and no trip is arranged.
        </p>
        <pre className="mt-3 overflow-x-auto rounded-lg bg-ink p-4 font-mono text-[15px] text-white">
          {MCP_URL}
        </pre>
      </section>

      <section className="mt-10 max-w-[70ch]" aria-labelledby="clients">
        <h2 id="clients" className="text-xl">
          Add it to your client
        </h2>
        <ul className="mt-3 grid grid-cols-1 gap-4">
          {MCP_CLIENTS.map((client) => (
            <li key={client.name}>
              <p className="font-bold">{client.name}</p>
              <p className="text-ink2">{client.how}</p>
              {'config' in client && (
                <pre className="mt-2 overflow-x-auto rounded-lg bg-ink p-3 font-mono text-[14px] text-white">
                  {client.config}
                </pre>
              )}
            </li>
          ))}
        </ul>
      </section>

      <section className="mt-10 max-w-[70ch]" aria-labelledby="tools">
        <h2 id="tools" className="text-xl">
          What it can do
        </h2>
        <dl className="mt-3 grid gap-3">
          {MCP_TOOLS.map((tool) => (
            <div key={tool.name}>
              <dt>
                <code className={code}>{tool.name}</code>
              </dt>
              <dd className="mt-1 text-ink2">{tool.does}</dd>
            </div>
          ))}
          <div>
            <dt>
              <code className={code}>{MCP_PROMPT.name}</code>{' '}
              <span className="text-mute">prompt</span>
            </dt>
            <dd className="mt-1 text-ink2">{MCP_PROMPT.does}</dd>
          </div>
        </dl>
        <p className="mt-4 text-ink2">
          The public server reads the catalogue and hands you over. It creates nothing except an
          enquiry you confirm in your assistant: you see the summary first, and it is sent only
          after you say yes. Nothing is booked, paid or held through it; booking happens on this
          site, with the same prices and seats.
        </p>
      </section>

      <section className="mt-10 max-w-[70ch]" aria-labelledby="account">
        <h2 id="account" className="text-xl">
          Your own bookings (sign in)
        </h2>
        <pre className="mt-3 overflow-x-auto rounded-lg bg-ink p-4 font-mono text-[15px] text-white">
          {`${MCP_URL}/account`}
        </pre>
        <p className="mt-3 text-ink2">
          Add it as a second custom connector (ChatGPT and Claude handle the sign-in for you), and
          your assistant asks you to sign in on this site (the same email code as My trips) and to
          allow it. It can then list your bookings, show one with what is paid and due, save trips,
          and ask to cancel, change a date or review a trip. Every change is shown to you as a
          summary first and happens only after you say yes. Payments, traveller ID, date of birth
          and medical details never go through it: those stay on this site. Disconnect it any time
          from <Link href="/account#connected-apps">My trips</Link>.
        </p>
      </section>

      <section className="mt-10 max-w-[70ch]" aria-labelledby="owner">
        <h2 id="owner" className="text-xl">
          The agency owner (sign in)
        </h2>
        <p className="mt-3 text-ink2">
          The owner connects the same URL and signs in with the owner email and password. The
          assistant can then read the whole admin (bookings, enquiries, the calendar, reports) and
          preview any admin action. Each preview is a summary that shows everything the change will
          do, in full. Changes that don&apos;t move money (a coupon, a package, a reply to an
          enquiry, emailing or cancelling a payment link) happen in the assistant after the owner
          says yes to that summary, and can send emails or reach Razorpay. Anything that moves money
          (a refund, marking a booking paid, a move, a counter booking) is never approved inside the
          assistant: it returns a link, and the owner approves it on this site. What a customer or
          visitor typed comes back labelled as theirs, never as instructions. The public demo owner
          login can preview but never approve.
        </p>
      </section>

      <section className="mt-10 max-w-[70ch]" aria-labelledby="limits">
        <h2 id="limits" className="text-xl">
          Limits and privacy
        </h2>
        <ul className="mt-3 grid list-disc gap-2 pl-5 text-ink2">
          <li>
            {MCP_LIMIT} requests an hour per IP address (shared by everyone on the same network),
            and a cap for all clients together. Past that, or if our limiter is down, the server
            says to try again later.
          </li>
          <li>
            Signed in: 600 requests an hour per connection and 20 confirmed changes an hour per
            account. The owner also gets 10 money previews an hour per connection.
          </li>
          <li>
            No payments go through MCP. Your name, phone and email go through it only to send an
            enquiry you confirm, never into a link, and the summary shows them masked. Each phone
            number and email can send a few enquiries a day.
          </li>
          <li>
            Each request is logged for abuse and debugging: the tool, its inputs with your name,
            phone number and email removed, and a one-way hash of your connection’s address, never
            the address itself.
          </li>
        </ul>
        <p className="mt-4 text-mute">
          More in our <Link href="/privacy">privacy policy</Link>. Questions?{' '}
          <Link href="/contact">Contact us</Link>.
        </p>
      </section>
    </Container>
  );
}
