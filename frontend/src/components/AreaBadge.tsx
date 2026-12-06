import { Badge, Group } from '@mantine/core'
import { AREA_COLORS, splitList } from '../constants'

// One Leadership Council area as a coloured tag. The same colour per area is
// used wherever areas appear (working groups, leadership positions), so a
// reader can match a representative to the groups in their area at a glance.
export function AreaBadge({ area, size }: { area: string; size?: string }) {
  return (
    <Badge variant="light" color={AREA_COLORS[area] ?? 'gray'} size={size}>
      {area}
    </Badge>
  )
}

// A comma-separated areas string ("Accelerator, Theory") as a row of tags;
// `empty` is shown when there are none.
export function AreaBadges({
  areas,
  size,
  empty = null,
}: {
  areas: string | null | undefined
  size?: string
  empty?: React.ReactNode
}) {
  const list = splitList(areas)
  if (!list.length) return <>{empty}</>
  return (
    <Group gap={4}>
      {list.map((area) => (
        <AreaBadge key={area} area={area} size={size} />
      ))}
    </Group>
  )
}
