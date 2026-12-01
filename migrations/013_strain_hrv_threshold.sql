-- 013_strain_hrv_threshold.sql -- strain_hrv_z_max: -1.4 -> -1.3.
--
-- Set by hand on .227 on 2026-11-30 after the first look at real data: the
-- confirmed illness morning had HRV at -1.37 SD and was missed at
-- -1.4. At -1.3 the strained days went from 18 to 20 (13 Nov and 28 Nov added).
--
-- A migration, not only the manual UPDATE, so a database rebuilt from raw/ gets
-- the same threshold. Only a row still at the old default is changed: a value
-- someone has tuned since is theirs to keep.

update analysis_config
   set value = -1.3
 where key = 'strain_hrv_z_max'
   and value = -1.4;
