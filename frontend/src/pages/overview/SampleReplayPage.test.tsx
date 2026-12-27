import '@/i18n'
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import SampleReplayPage from './SampleReplayPage'

describe('SampleReplayPage', () => {
  it('shows the frozen G01 answer and all included order rows without a live query input', () => {
    render(
      <MemoryRouter>
        <SampleReplayPage />
      </MemoryRouter>,
    )

    expect(screen.getByText('示例回放，未调用实时模型或 Agent。以下结果来自冻结样例和独立计算。')).toBeTruthy()
    expect(screen.getByText('1,296,792.26')).toBeTruthy()
    expect(screen.getAllByRole('row')).toHaveLength(15)
    expect(screen.queryByRole('textbox')).toBeNull()
  })

  it('opens the exact included order excerpt for source checking', async () => {
    render(
      <MemoryRouter>
        <SampleReplayPage />
      </MemoryRouter>,
    )

    await userEvent.click(screen.getByRole('button', { name: 'orders.csv 纳入行' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('140,S-0042,71,502.17,2026-08-28')
    expect(screen.getByRole('dialog')).toHaveTextContent('9204,S-0042,406,215.49,2026-11-16')
  })
})
