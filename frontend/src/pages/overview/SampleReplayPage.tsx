import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { ArrowLeft, ExternalLink, FileText, ShieldCheck, X } from 'lucide-react'

type SourceId = 'memo.txt' | 'suppliers.csv' | 'orders.csv'

type SampleOrder = {
  orderId: string
  quantity: number
  unitPrice: string
  dueDate: string
  lineTotal: string
}

const SAMPLE = {
  supplierNo: 'S-0042',
  supplierName: 'Northwind Components',
  country: 'DE',
  suspensionDate: '2026-08-14',
  orderCount: 14,
  totalAmount: '1,296,792.26',
  orderIds: ['140', '638', '1185', '3586', '4370', '4674', '4784', '5152', '5453', '6156', '6581', '6735', '6993', '9204'],
}

// These are the independently calculated G01 rows from the frozen fixture.
// Keep the fixture seed and source digests in the eval artifact, rather than
// pretending this page executed a live query.
const SAMPLE_ORDERS: SampleOrder[] = [
  { orderId: '140', quantity: 71, unitPrice: '502.17', dueDate: '2026-08-28', lineTotal: '35,654.07' },
  { orderId: '638', quantity: 46, unitPrice: '458.79', dueDate: '2026-11-10', lineTotal: '21,104.34' },
  { orderId: '1185', quantity: 380, unitPrice: '483.87', dueDate: '2026-10-26', lineTotal: '183,870.60' },
  { orderId: '3586', quantity: 268, unitPrice: '621.12', dueDate: '2026-11-08', lineTotal: '166,460.16' },
  { orderId: '4370', quantity: 378, unitPrice: '239.94', dueDate: '2026-12-11', lineTotal: '90,697.32' },
  { orderId: '4674', quantity: 152, unitPrice: '890.43', dueDate: '2026-10-28', lineTotal: '135,345.36' },
  { orderId: '4784', quantity: 110, unitPrice: '379.75', dueDate: '2026-09-24', lineTotal: '41,772.50' },
  { orderId: '5152', quantity: 293, unitPrice: '959.20', dueDate: '2026-08-27', lineTotal: '281,045.60' },
  { orderId: '5453', quantity: 272, unitPrice: '78.04', dueDate: '2026-12-06', lineTotal: '21,226.88' },
  { orderId: '6156', quantity: 60, unitPrice: '944.34', dueDate: '2026-08-26', lineTotal: '56,660.40' },
  { orderId: '6581', quantity: 128, unitPrice: '439.47', dueDate: '2026-11-03', lineTotal: '56,252.16' },
  { orderId: '6735', quantity: 195, unitPrice: '340.43', dueDate: '2026-09-03', lineTotal: '66,383.85' },
  { orderId: '6993', quantity: 368, unitPrice: '143.56', dueDate: '2026-12-25', lineTotal: '52,830.08' },
  { orderId: '9204', quantity: 406, unitPrice: '215.49', dueDate: '2026-11-16', lineTotal: '87,488.94' },
]

const ORDER_SOURCE_BODY = [
  'order_id,supplier_ref,quantity,unit_price,due_date',
  ...SAMPLE_ORDERS.map(order => `${order.orderId},S-0042,${order.quantity},${order.unitPrice},${order.dueDate}`),
].join('\n')

const SOURCES: Record<SourceId, { titleKey: string; body: string; noteKey: string }> = {
  'memo.txt': {
    titleKey: 'memo_source_title',
    body: 'Supplier S-0042 suspended shipments on 2026-08-14.',
    noteKey: 'memo_source_note',
  },
  'suppliers.csv': {
    titleKey: 'supplier_source_title',
    body: 'supplier_no,name,country\nS-0042,Northwind Components,DE\nS-0107,Northwind Components,US',
    noteKey: 'supplier_source_note',
  },
  'orders.csv': {
    titleKey: 'orders_source_title',
    body: ORDER_SOURCE_BODY,
    noteKey: 'orders_source_note',
  },
}

export default function SampleReplayPage() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const [activeSource, setActiveSource] = useState<SourceId | null>(null)

  const source = activeSource ? SOURCES[activeSource] : null

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <button
        type="button"
        onClick={() => navigate('/overview')}
        className="inline-flex items-center gap-2 text-sm text-gray-500 hover:text-gray-900"
      >
        <ArrowLeft size={16} aria-hidden="true" /> {t('sample.back_to_overview')}
      </button>

      <header className="space-y-2">
        <div className="flex items-center gap-2">
          <h2 className="text-2xl font-semibold text-gray-900">{t('sample.title')}</h2>
          <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-800">{t('sample.replay_badge')}</span>
        </div>
        <p className="max-w-3xl text-sm leading-6 text-gray-600">{t('sample.description')}</p>
      </header>

      <div className="flex items-start gap-3 rounded-xl border border-green-200 bg-green-50 p-4 text-sm text-green-900">
        <ShieldCheck size={18} className="mt-0.5 shrink-0" aria-hidden="true" />
        <p>{t('sample.replay_notice')}</p>
      </div>

      <section className="rounded-xl border bg-white p-5 shadow-sm">
        <h3 className="font-semibold text-gray-900">{t('sample.question_title')}</h3>
        <p className="mt-2 rounded-lg bg-gray-50 p-4 text-sm leading-6 text-gray-700">{t('sample.question')}</p>
      </section>

      <section className="rounded-xl border bg-white p-5 shadow-sm">
        <h3 className="font-semibold text-gray-900">{t('sample.answer_title')}</h3>
        <div className="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <AnswerItem label={t('sample.supplier')} value={`${SAMPLE.supplierName} (${SAMPLE.supplierNo})`} />
          <AnswerItem label={t('sample.country')} value={SAMPLE.country} />
          <AnswerItem label={t('sample.suspension_date')} value={SAMPLE.suspensionDate} />
          <AnswerItem label={t('sample.order_count')} value={String(SAMPLE.orderCount)} />
          <AnswerItem label={t('sample.total_amount')} value={SAMPLE.totalAmount} />
          <AnswerItem label={t('sample.currency')} value={t('sample.currency_unknown')} />
        </div>
        <div className="mt-5 grid gap-3 sm:grid-cols-2">
          <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
            <p className="font-medium">{t('sample.delay_status')}</p>
            <p className="mt-1">{t('sample.insufficient_evidence')}</p>
          </div>
          <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
            <p className="font-medium">{t('sample.penalty_status')}</p>
            <p className="mt-1">{t('sample.insufficient_evidence')}</p>
          </div>
        </div>
        <p className="mt-4 text-xs text-gray-500">{t('sample.calculation_note')}</p>
      </section>

      <section className="rounded-xl border bg-white p-5 shadow-sm">
        <div className="flex items-center justify-between gap-4">
          <div>
            <h3 className="font-semibold text-gray-900">{t('sample.orders_title')}</h3>
            <p className="mt-1 text-sm text-gray-600">{t('sample.orders_description')}</p>
          </div>
          <span className="shrink-0 rounded-full bg-gray-100 px-2.5 py-1 text-xs text-gray-600">{t('sample.order_count_badge', { count: SAMPLE_ORDERS.length })}</span>
        </div>
        <div className="mt-4 overflow-x-auto rounded-lg border">
          <table className="min-w-full divide-y text-left text-sm">
            <thead className="bg-gray-50 text-xs uppercase tracking-wide text-gray-500">
              <tr>
                <th className="px-3 py-2 font-medium">{t('sample.order_id')}</th>
                <th className="px-3 py-2 font-medium">{t('sample.quantity')}</th>
                <th className="px-3 py-2 font-medium">{t('sample.unit_price')}</th>
                <th className="px-3 py-2 font-medium">{t('sample.due_date')}</th>
                <th className="px-3 py-2 text-right font-medium">{t('sample.line_total')}</th>
              </tr>
            </thead>
            <tbody className="divide-y bg-white">
              {SAMPLE_ORDERS.map(order => (
                <tr key={order.orderId}>
                  <td className="whitespace-nowrap px-3 py-2 font-medium text-gray-900">{order.orderId}</td>
                  <td className="whitespace-nowrap px-3 py-2 text-gray-600">{order.quantity}</td>
                  <td className="whitespace-nowrap px-3 py-2 text-gray-600">{order.unitPrice}</td>
                  <td className="whitespace-nowrap px-3 py-2 text-gray-600">{order.dueDate}</td>
                  <td className="whitespace-nowrap px-3 py-2 text-right text-gray-900">{order.lineTotal}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="rounded-xl border bg-white p-5 shadow-sm">
        <div className="flex items-center gap-2">
          <FileText size={18} className="text-gray-600" aria-hidden="true" />
          <h3 className="font-semibold text-gray-900">{t('sample.sources_title')}</h3>
        </div>
        <p className="mt-1 text-sm text-gray-600">{t('sample.sources_description')}</p>
        <div className="mt-4 grid gap-3 sm:grid-cols-3">
          {(Object.keys(SOURCES) as SourceId[]).map(id => (
            <button
              key={id}
              type="button"
              onClick={() => setActiveSource(id)}
              className="flex items-center justify-between rounded-lg border px-3 py-3 text-left text-sm hover:border-gray-400 hover:bg-gray-50"
            >
              <span>{t(`sample.${SOURCES[id].titleKey}`)}</span>
              <ExternalLink size={15} className="text-gray-400" aria-hidden="true" />
            </button>
          ))}
        </div>
      </section>

      {source && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4" role="dialog" aria-modal="true" aria-label={t(`sample.${source.titleKey}`)}>
          <div className="w-full max-w-2xl rounded-xl bg-white p-5 shadow-xl">
            <div className="flex items-center justify-between gap-4">
              <h3 className="font-semibold text-gray-900">{t(`sample.${source.titleKey}`)}</h3>
              <button type="button" onClick={() => setActiveSource(null)} className="rounded p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-900" aria-label={t('sample.close_source')}>
                <X size={18} aria-hidden="true" />
              </button>
            </div>
            <pre className="mt-4 max-h-64 overflow-auto whitespace-pre-wrap rounded-lg bg-gray-50 p-4 text-xs leading-5 text-gray-700">{source.body}</pre>
            <p className="mt-3 text-xs text-gray-500">{t(`sample.${source.noteKey}`)}</p>
          </div>
        </div>
      )}
    </div>
  )
}

function AnswerItem({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg bg-gray-50 p-3">
      <dt className="text-xs text-gray-500">{label}</dt>
      <dd className="mt-1 text-sm font-medium text-gray-900">{value}</dd>
    </div>
  )
}
