import copy
import json
import unittest
from unittest.mock import patch

import oxygen_step as step
import report_review_elements as elements


def row(count, energy):
    geometry = ('O\n1\n20 0 0\n0 20 0\n0 0 20\nO\n' + str(count) +
                '\nDirect\n' + ''.join(f'{i*.06} 0 0\n' for i in range(count)))
    return dict(initial=geometry, final=geometry, energy=energy, modes=[['f','1567','194.313027']]*6,
                spin=2, mesh='1 1 1', scf=13, vectors=['1.232378 0 0 .707 0 0','0 0 0 -.707 0 0'])


class OxygenStepTests(unittest.TestCase):
    def test_triplet_and_geometry(self):
        gas = row(2,-9.8521716)
        ref = step.gas_reference(copy.deepcopy(gas),gas['energy'])
        self.assertAlmostEqual(ref['free'],-10.299776,places=6)
        for changes in [dict(spin=0),dict(scf=10),dict(initial=row(3,0)['initial']),
                        dict(vectors=['1.23 0 0 0 .707 0','0 0 0 0 -.707 0'])]:
            with self.assertRaises(ValueError):
                step.gas_reference(gas | changes,gas['energy'])

    @patch('automation.unknown.remote')
    @patch('oxygen_step.resolve_remote_path',side_effect=lambda server,path:'/project/'+path)
    def test_balanced_step_and_export(self,resolve,remote):
        tasks=[dict(task_id=t,task_type='opt',remote_dir=t) for t in ('a','b','gas')]
        states=[]
        for tid,energy,corr in [('a',-20,.3),('b',-14,.2)]:
            tasks.append(dict(task_id=tid+'f',remote_dir=tid+'/frac',correction=corr,correction_temp=298.15))
            states.append(dict(opt_task_id=tid,frac_task_id=tid+'f',corrected=True,correction_ev=corr,dft_energy_ev=energy))
        project=dict(tasks=tasks,server='s')
        doc=dict(metadata=dict(generated_at='test'),tasks=dict(groups=[]),science=dict(
            opt=[dict(task_name='O2',task_id='gas',final_energy_ev=-10,force_max_ev_per_a=.01)],
            free_energy=[dict(group_name='model',structures=states)]))
        remote.return_value=json.dumps([row(2,-10),row(3,-20),row(2,-14)])
        card=step.comparison(doc,project,['model'])
        self.assertAlmostEqual(card['results'][0]['value_ev'],5.9+card['gas']['free']/2)
        self.assertIn('配平反应自由能对比',elements.render_html(card | dict(id='card')))
        self.assertIn('数据来源',elements.markdown(card))
        for text in ('与优化末态匹配', '理想气体平动', '以下为初步比较'):
            self.assertNotIn(text, elements.markdown(card))
            self.assertIn(text, elements.markdown(card | dict(presentation=dict(show_warnings=True))))
        remote.return_value=json.dumps([row(2,-10),row(3,-20),row(1,-14)])
        with self.assertRaisesRegex(ValueError,'组成变化'):
            step.comparison(doc,project,['model'])
